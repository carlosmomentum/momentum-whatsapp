const previewableAttachments = new Set([
  "image/jpeg", "image/png", "image/webp", "video/mp4", "audio/ogg", "audio/mpeg", "audio/mp4"
]);

function attachmentPreviewButton(file, load, showError) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "message-attachment";
  const kind = file.mime.split("/")[0];
  button.textContent = (kind === "audio" ? "Escuchar " : "Ver ") + file.nombre;
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const blob = await load();
      if (!blob || !button.isConnected) return;
      const modal = document.createElement("dialog");
      modal.className = "attachment-viewer";
      modal.setAttribute("aria-label", file.nombre);
      const title = document.createElement("strong");
      title.textContent = file.nombre;
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "Cerrar vista de archivo";
      close.addEventListener("click", () => modal.close());
      const media = document.createElement(kind === "image" ? "img" : kind);
      if (media instanceof HTMLMediaElement) media.controls = true;
      else media.alt = file.nombre;
      const url = URL.createObjectURL(new Blob([blob], {type: file.mime}));
      media.src = url;
      modal.append(title, media, close);
      document.body.append(modal);
      modal.addEventListener("close", () => {
        URL.revokeObjectURL(url);
        modal.remove();
      }, {once: true});
      modal.showModal();
    } catch (_) {
      showError("No se pudo abrir la vista del archivo.");
    } finally {
      button.disabled = false;
    }
  });
  return button;
}
