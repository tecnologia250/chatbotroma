#!/usr/bin/env python3
"""
Interfaz grafica minima para consultar el panel interno de Grupo Roma
(usa panel_sync.py para bajar y parsear los datos).

Uso:
    python panel_gui.py
"""
import threading
import tkinter as tk
from tkinter import ttk

import panel_sync


class PanelApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Grupo Roma - Consulta de obras")
        self.root.geometry("700x500")
        self.projects: list = []

        top = ttk.Frame(root, padding=10)
        top.pack(fill="x")
        ttk.Label(top, text="Buscar proyecto o localidad:").pack(side="left")
        self.query_var = tk.StringVar()
        entry = ttk.Entry(top, textvariable=self.query_var)
        entry.pack(side="left", fill="x", expand=True, padx=8)
        entry.bind("<Return>", lambda e: self.search())
        ttk.Button(top, text="Buscar", command=self.search).pack(side="left")

        self.status_var = tk.StringVar(value="Cargando datos del panel...")
        ttk.Label(root, textvariable=self.status_var, foreground="gray").pack(anchor="w", padx=10)

        self.output = tk.Text(root, wrap="word", state="disabled")
        self.output.pack(fill="both", expand=True, padx=10, pady=10)

        self.load_projects()

    def load_projects(self):
        def worker():
            try:
                data = panel_sync.get_projects()
                self.root.after(0, self.on_loaded, data)
            except Exception as e:
                self.root.after(0, self.on_error, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def on_loaded(self, data: list):
        self.projects = data
        self.status_var.set(f"{len(data)} proyectos cargados. Escribi algo y apreta Enter.")
        self.show_text("\n\n".join(panel_sync.format_status(p) for p in data))

    def on_error(self, message: str):
        self.status_var.set("Error al cargar el panel.")
        self.show_text(f"No se pudo descargar el panel:\n{message}")

    def search(self):
        query = self.query_var.get().strip()
        if not self.projects:
            return
        if not query:
            self.show_text("\n\n".join(panel_sync.format_status(p) for p in self.projects))
            return
        matches = panel_sync.find_project(query, self.projects)
        if not matches:
            self.show_text(f"No se encontraron proyectos para '{query}'.")
            return
        self.show_text("\n\n".join(panel_sync.format_status(p) for p in matches))

    def show_text(self, text: str):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.insert("1.0", text)
        self.output.configure(state="disabled")


if __name__ == "__main__":
    root = tk.Tk()
    PanelApp(root)
    root.mainloop()
