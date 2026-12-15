// ESLint flat config — the react-hooks exhaustive-deps rule is the
// load-bearing gate here (previous suppressions were inert comments
// with no linter installed to honour them). Type-aware-type rules are
// intentionally out of scope; `tsc -b` (strict, noUnusedLocals) is the
// type gate, this file is the hooks/correctness gate.
import js from "@eslint/js";
import reactHooks from "eslint-plugin-react-hooks";
import tsParser from "@typescript-eslint/parser";

export default [
  js.configs.recommended,
  {
    files: ["src/**/*.{ts,tsx}"],
    plugins: { "react-hooks": reactHooks },
    rules: {
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "warn",
      "no-unused-vars": "off",
    },
    languageOptions: {
      parser: tsParser,
      parserOptions: { ecmaVersion: 2020, sourceType: "module", ecmaFeatures: { jsx: true } },
      globals: {
        window: "readonly",
        document: "readonly",
        navigator: "readonly",
        localStorage: "readonly",
        Storage: "readonly",
        crypto: "readonly",
        sessionStorage: "readonly",
        console: "readonly",
        setTimeout: "readonly",
        clearTimeout: "readonly",
        setInterval: "readonly",
        clearInterval: "readonly",
        requestAnimationFrame: "readonly",
        cancelAnimationFrame: "readonly",
        fetch: "readonly",
        WebSocket: "readonly",
        URL: "readonly",
        location: "readonly",
        history: "readonly",
        AbortController: "readonly",
        DOMException: "readonly",
        Headers: "readonly",
        getComputedStyle: "readonly",
        IntersectionObserver: "readonly",
        ResizeObserver: "readonly",
        HTMLElement: "readonly",
        HTMLDivElement: "readonly",
        HTMLButtonElement: "readonly",
        HTMLInputElement: "readonly",
        HTMLTextAreaElement: "readonly",
        KeyboardEvent: "readonly",
        Event: "readonly",
        MouseEvent: "readonly",
        ScrollBehavior: "readonly",
        File: "readonly",
        btoa: "readonly",
        RequestInit: "readonly",
        React: "readonly",
      },
    },
  },
];
