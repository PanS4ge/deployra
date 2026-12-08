"""Polskie znaki w imieniu i nazwisku nowego użytkownika nie mogą wywracać panelu."""


def test_add_user_with_polish_name(admin):
    r = admin.post("/settings/users/save", data={"id": "", "name": "Łucja", "surname": "Żółkiewska-Gęś", "email": "lucja@example.com",
                                                 "password": "bardzo-tajne", "scoped": "0"})  # fmt: skip
    assert r.status_code in (200, 204), r.text
    page = admin.get("/settings/users")
    assert page.status_code == 200 and "Żółkiewska-Gęś" in page.text
