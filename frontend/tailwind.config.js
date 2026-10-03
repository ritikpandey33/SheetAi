/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        // App-wide palette (2026-10-03): cool neutrals, a navy frame and one
        // blue accent, following the ERP-style design the user chose. The token
        // NAMES are unchanged so every existing screen (sheet, chat, modals)
        // moves to the new palette without being rewritten.
        primary: "#F4F6FA",        // panels, page canvas
        white: "#FFFFFF",
        hover: "#EEF2F7",
        active: "#E2E8F0",
        border: {
          DEFAULT: "#E3E8EF",
          input: "#D5DCE6",
        },
        text: {
          primary: "#0F172A",
          secondary: "#475569",
          muted: "#94A3B8",
        },
        // The frame: top bar and left navigation.
        nav: {
          DEFAULT: "#0B1730",
          raised: "#13213D",
          hover: "#1A2A4A",
          line: "#1E2D4D",
          text: "#C8D1E1",
          muted: "#7D8AA5",
        },
        brand: {
          DEFAULT: "#2563EB",
          hover: "#1D4ED8",
          light: "#EEF3FF",
          text: "#1E40AF",
        },
        accent: {
          green: "#16A34A",
          "green-light": "#ECFDF3",
          "green-text": "#15803D",
          "amber-bg": "#FFF4E5",
          "amber-text": "#B45309",
          "red-bg": "#FEECEC",
          "red-text": "#B91C1C",
        },
        button: {
          primary: "#2563EB",
          text: "#FFFFFF",
        }
      },
      fontFamily: {
        sans: ['"DM Sans"', 'sans-serif'],
        mono: ['"DM Mono"', 'monospace'],
      },
      fontSize: {
        base: '13px',
        small: '10px',
      }
    },
  },
  plugins: [],
}
