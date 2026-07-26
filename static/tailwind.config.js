/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        primary: "#4f388a",
        "primary-container": "#6750a4",
        "on-primary": "#ffffff",
        "surface-container-low": "#f7f2fa",
        "surface-container-lowest": "#ffffff",
        "on-surface-variant": "#494551",
        tertiary: "#765b00",
        "outline-variant": "#cbc4d2",
        background: "#fdf8ff",
        "on-background": "#1c1b20",
        "on-surface": "#1c1b20",
        surface: "#fdf8ff",
        "surface-container": "#f1ecf4",
        "surface-container-high": "#ebe6ee",
        "surface-container-highest": "#e6e1e9",
        "surface-variant": "#e6e1e9",
        outline: "#7a7582",
        secondary: "#63597c",
        "secondary-container": "#e0d4fd",
        "on-secondary": "#ffffff",
        "on-secondary-container": "#635a7c",
        "tertiary-container": "#c9a74d",
        "on-tertiary": "#ffffff",
        "on-tertiary-container": "#503d00",
        error: "#ba1a1a",
        "on-error": "#ffffff",
        "error-container": "#ffdad6",
        "on-error-container": "#93000a",
        "primary-fixed": "#e9ddff",
        "primary-fixed-dim": "#cfbdff",
        "on-primary-fixed": "#22005d",
        "on-primary-fixed-variant": "#4e378a",
        "secondary-fixed": "#e8ddff",
        "secondary-fixed-dim": "#cdc0e8",
        "on-secondary-fixed": "#1e1635",
        "on-secondary-fixed-variant": "#4a4263",
        "tertiary-fixed": "#ffdf93",
        "tertiary-fixed-dim": "#e7c365",
        "on-tertiary-fixed": "#241a00",
        "on-tertiary-fixed-variant": "#594400",
        "inverse-surface": "#312f35",
        "inverse-on-surface": "#f4eff7",
        "inverse-primary": "#cfbdff",
        "surface-tint": "#6750a4",
        "on-primary-container": "#e0d2ff",
        "surface-dim": "#ddd8e0",
        "surface-bright": "#fdf8ff"
      },
      fontFamily: {
        h1: ["Inter", "sans-serif"],
        h2: ["Inter", "sans-serif"],
        h3: ["Inter", "sans-serif"],
        body: ["Roboto", "sans-serif"],
        "body-lg": ["Roboto", "sans-serif"],
        "body-md": ["Roboto", "sans-serif"],
        "body-sm": ["Roboto", "sans-serif"],
        "label-caps": ["Nunito", "sans-serif"]
      },
      fontSize: {
        h1: ["40px", { lineHeight: "1.2", letterSpacing: "-0.02em", fontWeight: "700" }],
        h2: ["32px", { lineHeight: "1.3", letterSpacing: "-0.01em", fontWeight: "600" }],
        h3: ["24px", { lineHeight: "1.4", letterSpacing: "0", fontWeight: "600" }],
        "body-lg": ["18px", { lineHeight: "1.6", letterSpacing: "0", fontWeight: "400" }],
        "body-md": ["16px", { lineHeight: "1.6", letterSpacing: "0", fontWeight: "400" }],
        "body-sm": ["14px", { lineHeight: "1.5", letterSpacing: "0", fontWeight: "400" }],
        "label-caps": ["12px", { lineHeight: "1", letterSpacing: "0.05em", fontWeight: "600" }]
      },
      borderRadius: {
        DEFAULT: "0.125rem",
        lg: "0.25rem",
        xl: "0.5rem",
        "2xl": "0.75rem",
        full: "9999px"
      },
      spacing: {
        base: "4px",
        xs: "8px",
        sm: "16px",
        md: "24px",
        lg: "48px",
        xl: "80px",
        gutter: "24px",
        margin: "40px"
      }
    }
  },
  plugins: []
}
