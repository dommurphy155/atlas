/* iOS Safari keyboard: dvh does NOT shrink when the keyboard opens
   (it overlays the layout viewport), so a 100dvh chat leaves the
   composer floating with a dead gap above the keyboard. Track the
   visual viewport instead: --vvh is the actually-visible height and
   --vv-top its offset, so the chat shell can pin flush to what the
   user sees at every size/orientation.

   kb-open must ONLY mean "software keyboard is up". The old test
   (vv.height < innerHeight - 80) false-fired on Android Chrome,
   where innerHeight includes browser chrome the visual viewport
   excludes: scrolling toggled kb-open, the shell went position:fixed
   at --vvh, scroll reset to 0 and the page twitched / would not
   scroll at all (Overview, Yog's phone). So: require an editable
   element to be focused, and measure shrink against the largest
   visual height seen (URL-bar show/hide is ~60px; a keyboard is
   250px+), never against innerHeight. No vv "scroll" listener
   either — updating --vv-top mid-scroll moves the pinned shell
   under the user's finger, which is the twitch itself. */
export function trackVisualViewport() {
  const vv = window.visualViewport;
  if (!vv) return;
  let raf = 0;
  let baseline = vv.height;
  const editableFocused = () => {
    const el = document.activeElement as HTMLElement | null;
    return !!el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" ||
      el.isContentEditable);
  };
  const apply = () => {
    raf = 0;
    const root = document.documentElement;
    if (!editableFocused()) baseline = Math.max(baseline, vv.height);
    /* Always publish the visual rect: fixed overlays (operator FAB/
       panel/call) must clamp inside what is actually visible. With
       the iPad keyboard up iOS pans the visual viewport, so a panel
       positioned against the layout viewport clips off the left.
       Only overlay CSS consumes these vars — the chat shell still
       keys off --vvh/kb-open below, so no scroll twitch returns. */
    root.style.setProperty("--vv-w", `${Math.round(vv.width)}px`);
    root.style.setProperty("--vv-h", `${Math.round(vv.height)}px`);
    root.style.setProperty("--vv-left", `${Math.round(vv.offsetLeft)}px`);
    root.style.setProperty("--vv-top", `${Math.round(vv.offsetTop)}px`);
    const kbOpen = editableFocused() && vv.height < baseline - 120;
    if (kbOpen) {
      root.style.setProperty("--vvh", `${Math.round(vv.height)}px`);
      root.style.setProperty("--vv-top", `${Math.round(vv.offsetTop)}px`);
    } else {
      // Keyboard closed (or never opened): drop the pinned size entirely.
      // Leaving --vvh set kept .main-chat at keyboard height with a dead
      // gap at the bottom after the keyboard was dismissed.
      root.style.removeProperty("--vvh");
      /* --vv-top stays: overlay clamping needs the pan offset even
         with the keyboard closed (pinch-zoom pan). Chat shell only
         reads it under .kb-open, where it equals offsetTop anyway. */
    }
    document.body.classList.toggle("kb-open", kbOpen);
  };
  const queue = () => {
    if (!raf) raf = requestAnimationFrame(apply);
  };
  vv.addEventListener("resize", queue);
  /* Pan (keyboard focus scroll / pinch) moves offsetLeft/Top without
     a resize; overlays must follow or they clip off-screen. */
  vv.addEventListener("scroll", queue);
  window.addEventListener("orientationchange", () => {
    baseline = vv.height;
    queue();
  });
  document.addEventListener("focusin", queue);
  document.addEventListener("focusout", () => {
    queue();
    // iOS animates the keyboard away over ~300ms; if no vv resize lands
    // after it settles the pinned height would stick. Re-check late too.
    setTimeout(queue, 350);
  });
  apply();
}
