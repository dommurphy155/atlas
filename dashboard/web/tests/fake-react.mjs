// Minimal fake React hook runtime for socket-hook behavior tests.
// State lives on globalThis so the esbuild-bundled copy of this module
// (inlined into the module under test) and the test driver's import
// share one slot table.
const S = (globalThis.__fakeReact = globalThis.__fakeReact || {
  slots: [],
  idx: 0,
});

export function __beginRender() { S.idx = 0; }
export function __unmount() {
  for (const slot of S.slots) {
    if (slot && typeof slot.cleanup === "function") {
      try { slot.cleanup(); } catch { /* best-effort */ }
      slot.cleanup = null;
    }
  }
  S.slots = [];
}
export function __reset() { S.slots = []; S.idx = 0; }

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
    if (typeof slot.cleanup === "function") {
      try { slot.cleanup(); } catch { /* best-effort */ }
    }
    slot.deps = deps ? [...deps] : deps;
    const cleanup = fn();
    slot.cleanup = typeof cleanup === "function" ? cleanup : null;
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
