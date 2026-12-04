"use client";

import type { ReactNode } from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";

// The console's own palette (see globals.css), so an MUI screen sits next to the Tailwind ones without looking borrowed.
const theme = createTheme({
  cssVariables: true,
  palette: {
    primary: { main: "#1f2937" },
    warning: { main: "#b45309", light: "#fef3c7" },
    background: { default: "#f7f6f3", paper: "#ffffff" },
  },
  typography: { fontFamily: "var(--font-inter), system-ui, sans-serif", fontSize: 14 },
  shape: { borderRadius: 10 },
});

export default function MuiTheme({ children }: { children: ReactNode }) {
  return <ThemeProvider theme={theme}>{children}</ThemeProvider>;
}
