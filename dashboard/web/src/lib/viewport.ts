/* iOS Safari keyboard: dvh does NOT shrink when the keyboard opens
   (it overlays the layout viewport), so a 100dvh chat leaves the
   composer floating with a dead gap above the keyboard. Track the
   visual viewport instead: --vvh is the actually-visible height and
   --vv-top its offset, so the shell can pin flush to what the user
   sees at every size/orientation. */
export function trackVisualViewport() {
  const vv = window.visualViewport;
  if (!vv) return;
  let raf = 0;
  const apply = () => {
    raf = 0;
    const root = document.documentElement;
    root.style.setProperty("--vvh", `${Math.round(vv.height)}px`);
    root.style.setProperty("--vv-top", `${Math.round(vv.offsetTop)}px`);
    /* Keyboard open = visible height meaningfully below layout height. */
    document.body.classList.toggle(
      "kb-open",
      vv.height < window.innerHeight - 80,
    );
  };
  const queue = () => {
    if (!raf) raf = requestAnimationFrame(apply);
  };
  vv.addEventListener("resize", queue);
  vv.addEventListener("scroll", queue);
  window.addEventListener("orientationchange", queue);
  apply();
}
