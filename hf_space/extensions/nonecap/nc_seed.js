// Seed NoneCap settings on first run: auto-solve on, fast style, overlay ON.
// The status pill surfaces solver failures (e.g. API/credit errors) in
// screenshots — invaluable on headless hosts (HF Space) where no human
// watches the window. Only fills in what is missing so a user's own
// settings are never overwritten, except showOverlay which is forced on
// for diagnosability in this unattended bundle.
(() => {
  try {
    chrome.storage.local.get(["settings"], (cur) => {
      const s = (cur && cur.settings) || {};
      chrome.storage.local.set({
        settings: Object.assign(
          { autoSolve: true, style: "fast" },
          s,
          { showOverlay: true },
        ),
        firstRunSeen: true,
        noticeSeen: true,
      });
    });
  } catch (e) { /* not an extension context */ }
})();
