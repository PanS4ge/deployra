/* Deployra — Edytor wizualny i uniwersalny edytor plików (Alpine.js) */

document.addEventListener("alpine:init", () => {
  Alpine.data("visualEditor", (config) => {
    return {
      filePath: config.filePath || "",
      content: config.fileContent || "",
      originalContent: config.fileContent || "",
      saveUrl: config.saveUrl || "",
      readUrl: config.readUrl || "",
      canWrite: !!config.canWrite,
      isBinary: !!config.isBinary,
      isTruncated: !!config.isTruncated,
      previewUrl: config.previewUrl || "",

      mode: "split", // 'split' | 'code' | 'preview'
      device: "desktop", // 'desktop' | 'tablet' | 'mobile'
      clickToEdit: true,
      saving: false,
      isDirty: false,
      showFilePicker: false,
      fileFilter: "",
      lineNumbersText: "1",

      debounceTimer: null,
      isInternalSync: false,

      get isHtml() {
        const ext = this.filePath.split(".").pop().toLowerCase();
        return ["html", "htm", "xhtml"].includes(ext);
      },

      get isMarkdown() {
        const ext = this.filePath.split(".").pop().toLowerCase();
        return ["md", "markdown"].includes(ext);
      },

      get isImage() {
        const ext = this.filePath.split(".").pop().toLowerCase();
        return ["png", "jpg", "jpeg", "gif", "svg", "webp", "ico"].includes(ext);
      },

      init() {
        this.updateLineNumbers();
        if (!this.isHtml && !this.isMarkdown) {
          this.mode = "code";
        }
        
        // Inicjalne renderowanie podglądu dla plików HTML
        this.$nextTick(() => {
          if (this.isHtml) {
            this.renderPreview();
          }
        });

        // Nasłuchiwanie wiadomości z ramki podglądu (Click-to-Edit)
        window.addEventListener("message", (event) => {
          const frame = this.$refs.previewFrame;
          if (!frame || event.source !== frame.contentWindow || !this.clickToEdit) return;  // tylko z naszej ramki
          if (event.data && event.data.type === "deployra-editor-update" && typeof event.data.html === "string") {
            if (this.isInternalSync) return;
            this.isInternalSync = true;
            this.content = event.data.html;
            this.isDirty = this.content !== this.originalContent;
            this.updateLineNumbers();
            this.$nextTick(() => {
              this.isInternalSync = false;
            });
          }
        });

        // Skróty klawiszowe (Ctrl+S / Cmd+S)
        window.addEventListener("keydown", (e) => {
          if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
            e.preventDefault();
            if (this.canWrite && this.isDirty && !this.saving) {
              this.saveFile();
            }
          }
        });

        // Ostrzeżenie przed wyjściem przy niezapisanych zmianach
        window.addEventListener("beforeunload", (e) => {
          if (this.isDirty) {
            e.preventDefault();
            e.returnValue = "";
          }
        });
      },

      onCodeInput() {
        this.updateLineNumbers();
        this.isDirty = this.content !== this.originalContent;

        if (this.isInternalSync) return;

        if (this.isHtml && this.mode !== "code") {
          clearTimeout(this.debounceTimer);
          this.debounceTimer = setTimeout(() => {
            this.renderPreview();
          }, 150);
        }
      },

      onScrollTextarea(e) {
        const lineNums = this.$refs.lineNumbers;
        if (lineNums) {
          lineNums.scrollTop = e.target.scrollTop;
        }
      },

      onKeydown(e) {
        // Obsługa wcięcia Tab (wstaw 2 spacje zamiast utraty fokusu)
        if (e.key === "Tab") {
          e.preventDefault();
          const start = e.target.selectionStart;
          const end = e.target.selectionEnd;
          this.content = this.content.substring(0, start) + "  " + this.content.substring(end);
          this.$nextTick(() => {
            e.target.selectionStart = e.target.selectionEnd = start + 2;
            this.onCodeInput();
          });
        }
      },

      updateLineNumbers() {
        const count = (this.content.match(/\n/g) || []).length + 1;
        let nums = "";
        for (let i = 1; i <= count; i++) {
          nums += i + "\n";
        }
        this.lineNumbersText = nums;
      },

      toggleClickToEdit() {
        this.clickToEdit = !this.clickToEdit;
        if (this.isHtml) {
          this.renderPreview();
        }
      },

      renderPreview() {
        const iframe = this.$refs.previewFrame;
        if (!iframe) return;

        let src = this.content;

        // Jeśli tryb edycji kliknięciem jest włączony, wstrzykujemy skrypt i style pomocnicze
        if (this.clickToEdit) {
          const helperScript = `
            <style id="deployra-helper-style">
              [data-deployra-edit]:hover {
                outline: 2px dashed #0284c7 !important;
                outline-offset: 2px !important;
                cursor: text !important;
              }
              .deployra-active-edit {
                outline: 2px solid #8b5cf6 !important;
                background: rgba(139, 92, 246, 0.12) !important;
                outline-offset: 2px !important;
              }
            </style>
            <script id="deployra-helper-script">
              (function() {
                var clickToEdit = true;
                var editableTags = ['H1','H2','H3','H4','H5','H6','P','SPAN','A','LI','BUTTON','TD','TH','B','STRONG','EM','I','SMALL'];
                
                function markEditables() {
                  var all = document.querySelectorAll('*');
                  for (var i = 0; i < all.length; i++) {
                    var el = all[i];
                    if (editableTags.indexOf(el.tagName) !== -1) {
                      el.setAttribute('data-deployra-edit', 'true');
                    }
                  }
                }
                
                document.addEventListener('click', function(e) {
                  if (!clickToEdit) return;
                  var target = e.target.closest('[data-deployra-edit]');
                  if (target) {
                    e.preventDefault();
                    e.stopPropagation();
                    
                    var prev = document.querySelectorAll('.deployra-active-edit');
                    for (var i = 0; i < prev.length; i++) {
                      prev[i].classList.remove('deployra-active-edit');
                      prev[i].removeAttribute('contenteditable');
                    }
                    
                    target.setAttribute('contenteditable', 'true');
                    target.classList.add('deployra-active-edit');
                    target.focus();
                  }
                });

                document.addEventListener('input', function(e) {
                  if (!e.target.hasAttribute('contenteditable')) return;
                  // Tworzymy kopię dokumentu do wyczyszczenia tagów pomocniczych
                  var cloneDoc = document.documentElement.cloneNode(true);
                  var styleEl = cloneDoc.querySelector('#deployra-helper-style');
                  var scriptEl = cloneDoc.querySelector('#deployra-helper-script');
                  if (styleEl) styleEl.remove();
                  if (scriptEl) scriptEl.remove();
                  
                  var active = cloneDoc.querySelectorAll('[contenteditable], [data-deployra-edit], .deployra-active-edit');
                  for (var j = 0; j < active.length; j++) {
                    active[j].removeAttribute('contenteditable');
                    active[j].removeAttribute('data-deployra-edit');
                    active[j].classList.remove('deployra-active-edit');
                    if (active[j].getAttribute('class') === '') active[j].removeAttribute('class');
                  }
                  
                  var hasDoctype = ${/^\s*<!doctype/i.test(src)};
                  var htmlOut = cloneDoc.outerHTML;
                  if (hasDoctype) {
                    htmlOut = '<!DOCTYPE html>\\n' + htmlOut;
                  }
                  window.parent.postMessage({
                    type: 'deployra-editor-update',
                    html: htmlOut
                  }, '*');
                });

                document.addEventListener('blur', function(e) {
                  if (e.target && e.target.hasAttribute('contenteditable')) {
                    e.target.removeAttribute('contenteditable');
                    e.target.classList.remove('deployra-active-edit');
                  }
                }, true);

                if (document.readyState === 'loading') {
                  document.addEventListener('DOMContentLoaded', markEditables);
                } else {
                  markEditables();
                }
              })();
            </script>
          `;

          if (/<\/body>/i.test(src)) {
            src = src.replace(/<\/body>/i, helperScript + "</body>");
          } else {
            src += helperScript;
          }
        }

        iframe.srcdoc = src;
      },

      async saveFile() {
        if (!this.canWrite || this.saving) return;
        this.saving = true;

        try {
          const csrf = document.querySelector("meta[name=csrf-token]")?.content || "";
          const res = await fetch(this.saveUrl, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": csrf,
              "HX-Request": "true"
            },
            body: JSON.stringify({
              path: this.filePath,
              content: this.content
            })
          });

          if (!res.ok) {
            const errData = await res.json().catch(() => ({}));
            throw new Error(errData.detail || errData.message || res.statusText);
          }

          this.originalContent = this.content;
          this.isDirty = false;
          window.toast(window.I18N?.saved || "Plik został zapisany", "ok");
        } catch (err) {
          window.toast(String(err.message || err), "err");
        } finally {
          this.saving = false;
        }
      },

      async selectFile(newPath) {
        if (this.isDirty) {
          const msg = window.I18N?.editor_unsaved_confirm || "Masz niezapisane zmiany. Czy na pewno chcesz przełączyć plik?";
          if (!confirm(msg)) {
            return;
          }
        }

        try {
          const res = await fetch(`${this.readUrl}${this.readUrl.includes("?") ? "&" : "?"}path=${encodeURIComponent(newPath)}`);
          if (!res.ok) {
            const errTitle = window.I18N?.editor_read_error || "Błąd odczytu pliku";
            throw new Error(`${errTitle} (${res.status})`);
          }
          const data = await res.json();

          this.filePath = newPath;
          this.content = data.content || "";
          this.originalContent = this.content;
          this.isBinary = !!data.is_binary;
          this.isTruncated = !!data.truncated;
          this.isDirty = false;
          this.showFilePicker = false;

          this.updateLineNumbers();
          if (this.isHtml) {
            this.mode = "split";
            this.renderPreview();
          } else {
            this.mode = "code";
          }

          // Aktualizacja adresu URL w przeglądarce bez przeładowania
          const url = new URL(window.location);
          url.searchParams.set("path", newPath);
          window.history.replaceState({}, "", url);

        } catch (err) {
          window.toast(String(err.message || err), "err");
        }
      }
    };
  });
});
