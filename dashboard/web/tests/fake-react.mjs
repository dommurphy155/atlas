// Minimal fake React hook runtime for socket-hook behavior tests.
//
// Fidelity notes (why this file exists):
//  - Effects do NOT run during render. useEffect only QUEUES the effect;
//    __commit() runs pending effects (and cleanups for changed deps)
//    after the render pass completes — mirroring React's commit phase.
//    The original pong-clobber bug lived in the render/commit gap:
//    a render-time ref write clobbered the wrapper installed by the
//    mount effect. Running effects synchronously during render (the
//    old fake) masked exactly that interleaving.
//  - __deliverBetweenRenderAndCommit() is invoked by tests to simulate
//    a frame arriving after render but before effects commit.
// State lives on globalThis so the esbuild-bundled copy of this module
// (inlined into the module under test) and the test driver's import
// share one slot table.
const S = (globalThis.__fakeReact = globalThis.__fakeReact || {
  slots: [],
  idx: 0,
  pendingEffects: [],
});

export function __beginRender() { S.idx = 0; }

export function __commit() {
  const pending = S.pendingEffects.splice(0, S.pendingEffects.length);
  for (const job of pending) job();
}

export function __unmount() {
  S.pendingEffects.length = 0;
  for (const slot of S.slots) {
    if (slot && typeof slot.cleanup === "function") {
      try { slot.cleanup(); } catch { /* best-effort */ }
      slot.cleanup = null;
    }
  }
  S.slots = [];
}
export function __reset() {
  S.slots = [];
  S.idx = 0;
  S.pendingEffects.length = 0;
}

export function useRef(init) {
  const i = S.idx++;
  if (!S.slots[i] || !("current" in S.slots[i])) {
    S.slots[i] = { current: init, cleanup: null, deps: undefined, isEffect: false };
  }
  return S.slots[i];
}

export function useCallback(fn, deps) {
  const i = S.idx++;
  let slot = S.slots[i];
  if (!slot || !slot.isCallback) {
    slot = { current: fn, deps: deps ? [...deps] : deps, isCallback: true, cleanup: null, isEffect: false };
    S.slots[i] = slot;
    return fn;
  }
  const changed =
    !slot.deps || !deps || deps.length !== slot.deps.length ||
    deps.some((d, j) => !Object.is(d, slot.deps[j]));
  if (changed) {
    slot.current = fn;
    slot.deps = deps ? [...deps] : deps;
  }
  return slot.current;
}

export function useEffect(fn, deps) {
  const i = S.idx++;
  let slot = S.slots[i];
  if (!slot || !slot.isEffect) {
    slot = { current: undefined, cleanup: null, deps: undefined, isEffect: true };
    S.slots[i] = slot;
  }
  const changed =
    !slot.deps || !deps || deps.length !== slot.deps.length ||
    deps.some((d, j) => !Object.is(d, slot.deps[j]));
  if (changed) {
    S.pendingEffects.push(() => {
      if (typeof slot.cleanup === "function") {
        try { slot.cleanup(); } catch { /* best-effort */ }
        slot.cleanup = null;
      }
      slot.deps = deps ? [...deps] : deps;
      const cleanup = fn();
      slot.cleanup = typeof cleanup === "function" ? cleanup : null;
    });
  }
}

export function useState(init) {
  const i = S.idx++;
  if (!S.slots[i] || !("current" in S.slots[i])) {
    S.slots[i] = { current: typeof init === "function" ? init() : init, cleanup: null, deps: undefined, isEffect: false };
  }
  const slot = S.slots[i];
  const set = (v) => { slot.current = typeof v === "function" ? v(slot.current) : v; };
  return [slot.current, set];
}

export function createContext(def) {
  return { _default: def, Provider: () => null };
}
export function useContext(ctx) { return ctx?._default ?? true; }
export function useMemo(fn) { return fn(); }
export function useLayoutEffect(fn, deps) { return useEffect(fn, deps); }
export default {};
// Stubs for component-library imports (lucide-react via Sidebar) pulled
// into hook bundles under test; never actually rendered.
export function forwardRef(fn) { return fn; }
export function createElement(type, props, ...children) {
  return { type, props, children };
}
export function memo(fn) { return fn; }
export const Fragment = Symbol("Fragment");
