(() => {
  "use strict";

  // Helper sends Ctrl+Shift+Y. This content-script listener runs directly
  // inside the active YouTube page, so requestPictureInPicture() is called
  // synchronously from the trusted keyboard event (user activation).
  const HOTKEY_CODE = "KeyY";
  const TOAST_ID = "helper-opera-pip-toast";

  function showToast(message, isError = false) {
    try {
      const old = document.getElementById(TOAST_ID);
      if (old) old.remove();

      const toast = document.createElement("div");
      toast.id = TOAST_ID;
      toast.textContent = message;
      Object.assign(toast.style, {
        position: "fixed",
        zIndex: "2147483647",
        top: "18px",
        right: "18px",
        maxWidth: "360px",
        padding: "11px 15px",
        borderRadius: "10px",
        color: "#fff",
        background: isError ? "rgba(150, 35, 35, .96)" : "rgba(25, 25, 25, .94)",
        boxShadow: "0 4px 18px rgba(0,0,0,.35)",
        font: "13px/1.4 Arial, sans-serif",
        pointerEvents: "none"
      });
      (document.body || document.documentElement).appendChild(toast);
      window.setTimeout(() => toast.remove(), 2600);
    } catch (_) {
      // The PiP action itself must not fail just because a status toast failed.
    }
  }

  function findMainVideo() {
    const videos = Array.from(document.querySelectorAll("video")).filter((video) => {
      if (video.disablePictureInPicture || video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) {
        return false;
      }
      if (!video.videoWidth || !video.videoHeight) return false;
      const rect = video.getBoundingClientRect();
      return rect.width > 80 && rect.height > 45;
    });

    videos.sort((a, b) => {
      const aMain = a.classList.contains("html5-main-video") ? 1 : 0;
      const bMain = b.classList.contains("html5-main-video") ? 1 : 0;
      if (aMain !== bMain) return bMain - aMain;
      const aRect = a.getBoundingClientRect();
      const bRect = b.getBoundingClientRect();
      return (bRect.width * bRect.height) - (aRect.width * aRect.height);
    });
    return videos[0] || null;
  }

  function togglePictureInPicture() {
    if (location.hostname !== "www.youtube.com" && location.hostname !== "youtube.com") {
      showToast("Helper PiP: активная вкладка не является YouTube.", true);
      return;
    }

    if (document.pictureInPictureElement) {
      // Invoke directly within the key event to preserve user activation.
      const exitPromise = document.exitPictureInPicture();
      exitPromise.then(
        () => showToast("Всплывающее окно закрыто."),
        (error) => showToast(`Не удалось закрыть PiP: ${error.message || error}`, true)
      );
      return;
    }

    if (!document.pictureInPictureEnabled) {
      showToast("Opera не разрешает Picture-in-Picture для этой страницы.", true);
      return;
    }

    const video = findMainVideo();
    if (!video) {
      showToast("Не найдено готовое видео для всплывающего окна.", true);
      return;
    }

    // Do not await anything before this call: it must stay inside the trusted
    // Ctrl+Shift+Y event handler to satisfy the browser's user-activation rule.
    const requestPromise = video.requestPictureInPicture();
    requestPromise.then(
      () => showToast("Видео открыто во всплывающем окне Opera."),
      (error) => showToast(`Opera не открыла PiP: ${error.message || error}`, true)
    );
  }

  document.addEventListener("keydown", (event) => {
    const isHelperHotkey = event.ctrlKey && event.shiftKey && !event.altKey &&
      !event.metaKey && !event.repeat && event.code === HOTKEY_CODE;
    if (!isHelperHotkey) return;

    // Stop YouTube/page shortcuts from also processing the extension hotkey.
    event.preventDefault();
    event.stopPropagation();
    if (typeof event.stopImmediatePropagation === "function") event.stopImmediatePropagation();
    togglePictureInPicture();
  }, true);
})();
