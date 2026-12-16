import asyncio
import time
import pytest
from deployra_panel.db import Database
from deployra_panel.services.persistent_jobs import PersistentJobRegistry


@pytest.fixture
def db(tmp_path):
    d = Database(f"sqlite:///{tmp_path / 'test.db'}")
    d.migrate()
    return d


def test_persistent_jobs_save_and_reload(db):
    async def _test():
        reg = PersistentJobRegistry(db)
        
        # Start and finish a job
        def work(job):
            job.log("Starting job")
            job.log("Step 1 done")
            return {"status": "ok", "items": 5}

        job = reg.start("test_kind", "Test Job Title", work)
        await asyncio.sleep(0.1)

        assert job.status == "ok"
        assert job.result == {"status": "ok", "items": 5}
        assert len(job.lines) == 2

        # Verify reloading in a new registry instance (simulating restart)
        reg2 = PersistentJobRegistry(db)
        loaded = reg2.get(job.id)
        assert loaded is not None
        assert loaded.id == job.id
        assert loaded.title == "Test Job Title"
        assert loaded.status == "ok"
        assert loaded.result == {"status": "ok", "items": 5}
        assert loaded.lines == ["Starting job", "Step 1 done"]

    asyncio.run(_test())


def test_interrupted_jobs_on_restart(db):
    # Insert a job directly into DB with status 'running' to simulate power loss / crash
    db.execute(
        """INSERT INTO jobs (id, kind, title, status, error, result, lines, created, finished)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ["interrupted123", "update", "Aktualizacja do 1.2.0", "running", None, None, '["Pobieranie..."]', time.time(), None]
    )

    reg = PersistentJobRegistry(db)
    job = reg.get("interrupted123")
    assert job is not None
    assert job.status == "error"
    assert "Przerwane przez restart panelu" in job.error
    assert any("Przerwane" in line for line in job.lines)


def test_archive_failed_jobs(admin):
    """Przycisk chowa tylko zakończone błędem; log zostaje, archiwum przetrwa restart i da się je przywrócić."""
    from deployra_common.jobs import JobFailed

    panel = admin.app.state.panel

    def boom(job):
        raise JobFailed("brak miejsca")

    async def _run():
        started = [panel.jobs.start("deploy", "Wdrożenie padło", boom), panel.jobs.start("cert", "Certyfikat padł", boom),
                   panel.jobs.start("deploy", "Wdrożenie udane", lambda job: None)]  # fmt: skip
        while not all(j.done and j.finished for j in started):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        return started

    failed, cert, good = asyncio.run(_run())
    html = {"HX-Request": ""}
    page = admin.get("/jobs", headers=html).text
    assert "Archiwizuj wszystkie z błędem (2)" in page and "Archiwum" not in page
    assert admin.post("/jobs/archive-failed").status_code == 204
    page = admin.get("/jobs", headers=html).text
    assert "Wdrożenie udane" in page and "Wdrożenie padło" not in page and "Archiwizuj" not in page and "Archiwum (2)" in page
    assert "Certyfikat padł" not in admin.get("/", headers=html).text
    archive = admin.get("/jobs?archived=1", headers=html).text
    assert "Wdrożenie padło" in archive and "Certyfikat padł" in archive and "Wdrożenie udane" not in archive
    assert admin.get(f"/jobs/{failed.id}", headers=html).status_code == 200  # log nadal otwiera się z linku

    reloaded = PersistentJobRegistry(panel.db)  # po restarcie panelu
    assert reloaded.get(cert.id).archived and not reloaded.get(good.id).archived
    reloaded.save_job(reloaded.get(cert.id))  # ponowny zapis nie wyjmuje z archiwum
    assert panel.db.fetchone("SELECT archived FROM jobs WHERE id = ?", [cert.id])["archived"] == 1

    assert admin.post("/jobs/restore-archived").status_code == 204
    assert "Wdrożenie padło" in admin.get("/jobs", headers=html).text
    assert "Archiwum jest puste" in admin.get("/jobs?archived=1", headers=html).text


def test_old_errors_archive_themselves(admin):
    import time

    from deployra_common.jobs import Job
    from deployra_panel.services import watch

    panel, html = admin.app.state.panel, {"HX-Request": ""}

    def add(title, days, status="error"):
        job = Job("deploy", title)
        job.status, job.created, job.finished = status, time.time() - days * 86400, time.time() - days * 86400
        panel.jobs._jobs[job.id] = job
        panel.jobs.save_job(job)
        return job

    old, fresh, good = add("stary błąd", 8), add("świeży błąd", 2), add("stare udane", 20, "ok")
    asyncio.run(watch.archive_jobs(panel))  # domyślnie po 7 dniach
    assert old.archived and not fresh.archived and not good.archived
    admin.post("/jobs/restore-archived")
    asyncio.run(watch.archive_jobs(panel))
    assert not old.archived  # przywrócony ręcznie zostaje

    assert "po 7 dn." in admin.get("/settings", headers=html).text
    panel.db.set_setting("jobs_restored_at", None)
    assert admin.post("/settings", data={"jobs_archive_days": "0"}).status_code == 200
    asyncio.run(watch.archive_jobs(panel))
    assert not old.archived and panel.jobs.archive_days() == 0
    admin.post("/settings", data={"jobs_archive_days": "1"})  # zmiana działa od razu
    assert old.archived and fresh.archived
    admin.post("/settings", data={"base_domain": "example.com"})  # formularz bez tego pola niczego nie zmienia
    assert panel.jobs.archive_days() == 1
