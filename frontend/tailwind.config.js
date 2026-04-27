/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        primary: "#FAFAF7",
        white: "#FFFFFF",
        hover: "#EEEBE4",
        active: "#E6E2D8",
        border: {
          DEFAULT: "#EEEBE4",
          input: "#E0DDD6",
        },
        text: {
          primary: "#1C1C1A",
          secondary: "#555555",
          muted: "#AAAAAA",
        },
        accent: {
          green: "#2E7D52",
          "green-light": "#EEF5F1",
          "green-text": "#1E6B40",
          "amber-bg": "#FEF3DE",
          "amber-text": "#8A5C00",
          "red-bg": "#FDEAEA",
          "red-text": "#8A2020",
        },
        button: {
          primary: "#1C1C1A",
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
