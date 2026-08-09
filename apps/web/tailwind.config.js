/** @type {import('tailwindcss').Config} */

/** 所有颜色都来自 CSS 变量（空格分隔的 RGB 通道），因此支持 Tailwind 的透明度修饰符。 */
const token = (name) => `rgb(var(${name}) / <alpha-value>)`;

export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        /* 表面层次 */
        canvas: token("--sw-canvas"),
        surface: token("--sw-surface"),
        raised: token("--sw-raised"),
        fill: token("--sw-fill"),
        "fill-strong": token("--sw-fill-strong"),

        /* 描边 */
        line: token("--sw-line"),
        "line-strong": token("--sw-line-strong"),

        /* 文字 */
        ink: token("--sw-ink"),
        "ink-soft": token("--sw-ink-soft"),
        "ink-faint": token("--sw-ink-faint"),
        "ink-invert": token("--sw-ink-invert"),

        /* 强调色 */
        accent: token("--sw-accent"),
        "accent-soft": token("--sw-accent-soft"),
        "accent-ink": token("--sw-accent-ink"),
        "accent-line": token("--sw-accent-line"),

        /* 主操作（浅色近黑 / 深色近白） */
        solid: token("--sw-solid"),
        "solid-ink": token("--sw-solid-ink"),
        "solid-hover": token("--sw-solid-hover"),

        /* 品牌深色面（不随主题反转） */
        brand: token("--sw-brand"),
        "brand-ink": token("--sw-brand-ink"),

        /* 语义色 */
        positive: token("--sw-positive"),
        "positive-soft": token("--sw-positive-soft"),
        "positive-ink": token("--sw-positive-ink"),
        "positive-line": token("--sw-positive-line"),
        caution: token("--sw-caution"),
        "caution-soft": token("--sw-caution-soft"),
        "caution-ink": token("--sw-caution-ink"),
        "caution-line": token("--sw-caution-line"),
        critical: token("--sw-critical"),
        "critical-soft": token("--sw-critical-soft"),
        "critical-ink": token("--sw-critical-ink"),
        "critical-line": token("--sw-critical-line"),

        overlay: token("--sw-overlay"),

        /* 兼容旧别名 */
        page: token("--sw-canvas"),
        card: token("--sw-surface"),
        border: token("--sw-line"),
        primary: token("--sw-accent"),
        success: token("--sw-positive"),
        warning: token("--sw-caution"),
        danger: token("--sw-critical"),
      },
      fontFamily: {
        sans: "var(--sw-font-sans)",
        mono: "var(--sw-font-mono)",
      },
      fontSize: {
        "2xs": ["0.6875rem", { lineHeight: "1rem" }],
        "3xs": ["0.625rem", { lineHeight: "0.875rem" }],
        display: ["1.4375rem", { lineHeight: "1.85rem", letterSpacing: "-0.017em" }],
      },
      letterSpacing: {
        eyebrow: "0.14em",
      },
      borderRadius: {
        field: "10px",
        card: "14px",
        panel: "18px",
      },
      boxShadow: {
        card: "var(--sw-shadow-card)",
        raised: "var(--sw-shadow-raised)",
        pop: "var(--sw-shadow-pop)",
        modal: "var(--sw-shadow-modal)",
        focus: "0 0 0 3px rgb(var(--sw-accent) / 0.22)",
        inset: "inset 0 1px 0 0 rgb(var(--sw-ink) / 0.04)",
      },
      spacing: {
        sidebar: "17rem",
        topbar: "3.5rem",
      },
      maxWidth: {
        shell: "1440px",
      },
      transitionTimingFunction: {
        emphasis: "cubic-bezier(0.22, 1, 0.36, 1)",
      },
      keyframes: {
        "sw-fade": { from: { opacity: "0" }, to: { opacity: "1" } },
        "sw-pop": {
          from: { opacity: "0", transform: "translateY(6px) scale(0.985)" },
          to: { opacity: "1", transform: "translateY(0) scale(1)" },
        },
        "sw-sheet": {
          from: { opacity: "0", transform: "translateY(16px)" },
          to: { opacity: "1", transform: "translateY(0)" },
        },
        "sw-slide-left": {
          from: { transform: "translateX(100%)" },
          to: { transform: "translateX(0)" },
        },
        "sw-stripe": { to: { backgroundPosition: "-1.5rem 0" } },
        "sw-pulse": { "0%, 100%": { opacity: "1" }, "50%": { opacity: "0.35" } },
        "sw-shimmer": { to: { transform: "translateX(100%)" } },
      },
      animation: {
        fade: "sw-fade 0.18s ease-out both",
        pop: "sw-pop 0.22s cubic-bezier(0.22, 1, 0.36, 1) both",
        sheet: "sw-sheet 0.26s cubic-bezier(0.22, 1, 0.36, 1) both",
        "slide-left": "sw-slide-left 0.26s cubic-bezier(0.22, 1, 0.36, 1) both",
        stripe: "sw-stripe 0.9s linear infinite",
        breathe: "sw-pulse 2s ease-in-out infinite",
        shimmer: "sw-shimmer 1.6s ease-in-out infinite",
      },
    },
  },
  plugins: [],
};
