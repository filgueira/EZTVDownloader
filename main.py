r"""
EZTV Torrent Downloader - Aplicação Desktop (.exe) e CLI
Pesquisa séries em https://eztvx.to pelo prefixo escolhido e descarrega
o ficheiro .torrent mais atual para a pasta configurada (por defeito:
d:\PARTILHA\BiglyBT\torrent_in).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import queue
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from app_config import AppConfig, DownloadHistory, get_app_data_dir
from eztv_client import DEFAULT_BASE_URL, DEFAULT_DEST_DIR, EZTVClient, TorrentItem, filter_torrents


QUALITY_OPTIONS = ("Qualquer", "1080p", "720p", "480p", "x265/HEVC")


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _attach_parent_console_if_needed() -> None:
    """When built with --windowed, re-attach to parent terminal if invoked via CLI."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    try:
        if ctypes.windll.kernel32.AttachConsole(-1):
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# CLI Mode
# ---------------------------------------------------------------------------

def run_cli(args: argparse.Namespace) -> int:
    _attach_parent_console_if_needed()
    cfg = AppConfig.load()
    history = DownloadHistory()

    dest_dir = args.dest or cfg.dest_dir or DEFAULT_DEST_DIR
    base_url = args.site or cfg.base_url or DEFAULT_BASE_URL
    quality = args.quality or cfg.quality_filter or "Qualquer"
    open_filter = args.open_filter if args.open_filter is not None else (cfg.open_filter or "")
    skip_downloaded = args.skip_downloaded or cfg.skip_downloaded

    log_file = get_app_data_dir() / "eztv_downloader.log"

    def log(msg: str) -> None:
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        try:
            print(line, flush=True)
        except Exception:
            pass
        try:
            with log_file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    prefixes: list[str] = []
    if getattr(args, "positional_prefixes", None):
        prefixes.extend(args.positional_prefixes)
    if args.prefix:
        prefixes.extend(args.prefix)
    if args.all:
        prefixes.extend(cfg.prefixes)

    # Deduplicate preserving order
    seen: set[str] = set()
    unique_prefixes: list[str] = []
    for p in prefixes:
        p_clean = p.strip()
        if p_clean and p_clean.lower() not in seen:
            seen.add(p_clean.lower())
            unique_prefixes.append(p_clean)

    if not unique_prefixes:
        log("Nenhum prefixo indicado. Use --prefix \"Nome da Serie S01\" ou --all.")
        return 1

    client = EZTVClient(base_url=base_url, log_callback=log)
    exit_code = 0

    for prefix in unique_prefixes:
        log(f"=== Série: {prefix} ===")
        try:
            results = client.search_prefix(
                prefix,
                quality_filter=quality,
                open_filter=open_filter,
            )
        except Exception as e:
            log(f"Erro na pesquisa de '{prefix}': {e}")
            exit_code = 2
            continue

        if not results:
            log(f"Nenhum torrent encontrado para o prefixo '{prefix}'.")
            exit_code = 1
            continue

        if args.list_only:
            for idx, item in enumerate(results[:20], start=1):
                log(
                    f"  {idx:2d}. [{item.date_str}] {item.title} "
                    f"({item.size_str}, seeds={item.seeds})"
                )
            continue

        latest = results[0]
        log(f"Mais atual encontrado: {latest.title} ({latest.date_str}, {latest.size_str})")

        if skip_downloaded and latest.hash_is_reliable and history.contains(latest.info_hash):
            log(f"Ignorado (já existe no histórico de downloads): {latest.title}")
            continue

        try:
            saved_path = client.download_torrent_file(latest, dest_dir=dest_dir, overwrite=True)
            history.record(latest.info_hash, latest.title, str(saved_path))
            log(f"CONCLUÍDO: {saved_path}")
        except Exception as e:
            log(f"ERRO ao baixar '{latest.title}': {e}")
            exit_code = 2

    return exit_code


# ---------------------------------------------------------------------------
# GUI Mode (Tkinter / TTK)
# ---------------------------------------------------------------------------

class EZTVDownloaderApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("EZTV Torrent Downloader")
        self.root.geometry("1040x700")
        self.root.minsize(880, 580)

        self.config = AppConfig.load()
        self.history = DownloadHistory()
        self.all_fetched_results: list[TorrentItem] = []
        self.current_results: list[TorrentItem] = []
        self.checked_keys: set[str] = set()
        self.busy = False
        self._ui_queue: queue.Queue = queue.Queue()

        self.var_base_url = tk.StringVar(value=self.config.base_url)
        self.var_dest_dir = tk.StringVar(value=self.config.dest_dir)
        self.var_prefix_input = tk.StringVar(
            value=self.config.prefixes[0] if self.config.prefixes else "The Curse of Oak Island S14"
        )
        self.var_quality = tk.StringVar(
            value=self.config.quality_filter if self.config.quality_filter in QUALITY_OPTIONS else "Qualquer"
        )
        self.var_open_filter = tk.StringVar(value=self.config.open_filter)
        self.var_results_summary = tk.StringVar(value="")
        self.var_skip_downloaded = tk.BooleanVar(value=self.config.skip_downloaded)
        self.var_status = tk.StringVar(value="Pronto.")

        self._setup_style()
        self._build_ui()
        self.var_open_filter.trace_add("write", lambda *_: self._apply_live_filters())
        self.var_quality.trace_add("write", lambda *_: self._apply_live_filters())
        self._refresh_prefix_listbox()
        self._log("Aplicação iniciada. Site: " + self.config.base_url)
        self._log("Pasta de destino: " + self.config.dest_dir)
        if self.config.open_filter:
            self._log("Filtro aberto ativo: " + self.config.open_filter)
        self._poll_queue()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        available = style.theme_names()
        if "vista" in available:
            style.theme_use("vista")
        elif "clam" in available:
            style.theme_use("clam")

        style.configure("Header.TLabel", font=("Segoe UI", 13, "bold"))
        style.configure("Subtle.TLabel", foreground="#555555", font=("Segoe UI", 9))
        style.configure("Primary.TButton", font=("Segoe UI", 9, "bold"), padding=(10, 6))
        style.configure("Action.TButton", font=("Segoe UI", 9), padding=(8, 5))
        style.configure("Treeview", rowheight=24, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        # Header
        hdr = ttk.Frame(outer)
        hdr.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(hdr, text="EZTV Torrent Downloader", style="Header.TLabel").pack(side=tk.LEFT)
        ttk.Label(
            hdr,
            text="Pesquisa por prefixo em eztvx.to e descarrega o .torrent mais atual",
            style="Subtle.TLabel",
        ).pack(side=tk.LEFT, padx=(12, 0), pady=(4, 0))

        # Settings frame (Site + Destino)
        cfg_frame = ttk.LabelFrame(outer, text="Configuração", padding=8)
        cfg_frame.pack(fill=tk.X, pady=(0, 10))
        cfg_frame.columnconfigure(1, weight=1)

        ttk.Label(cfg_frame, text="Pasta de Destino:").grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=3)
        ttk.Entry(cfg_frame, textvariable=self.var_dest_dir).grid(row=0, column=1, sticky=tk.EW, pady=3)
        ttk.Button(cfg_frame, text="Procurar...", command=self._browse_dest_dir, width=12).grid(
            row=0, column=2, padx=(6, 0), pady=3
        )
        ttk.Button(cfg_frame, text="Abrir Pasta", command=self._open_dest_dir, width=12).grid(
            row=0, column=3, padx=(6, 0), pady=3
        )

        ttk.Label(cfg_frame, text="Site EZTV:").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=3)
        site_row = ttk.Frame(cfg_frame)
        site_row.grid(row=1, column=1, columnspan=3, sticky=tk.EW, pady=3)
        site_row.columnconfigure(0, weight=1)
        ttk.Entry(site_row, textvariable=self.var_base_url, width=32).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(site_row, text="Qualidade:").pack(side=tk.LEFT, padx=(14, 6))
        ttk.Combobox(
            site_row,
            textvariable=self.var_quality,
            values=QUALITY_OPTIONS,
            state="readonly",
            width=12,
        ).pack(side=tk.LEFT)

        # Main split pane (Left: Series Prefixes | Right: Results Table)
        paned = ttk.PanedWindow(outer, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        # --- Left panel: Prefixes ---
        left_frame = ttk.LabelFrame(paned, text="Séries Escolhidas (Prefixos)", padding=8)
        paned.add(left_frame, weight=2)

        ttk.Label(
            left_frame,
            text='Prefixo até temporada/episódio (ex: "The Curse of Oak Island S01E23"):',
            style="Subtle.TLabel",
            wraplength=310,
        ).pack(anchor=tk.W)

        input_row = ttk.Frame(left_frame)
        input_row.pack(fill=tk.X, pady=(4, 6))
        self.entry_prefix = ttk.Entry(input_row, textvariable=self.var_prefix_input)
        self.entry_prefix.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.entry_prefix.bind("<Return>", lambda _e: self._on_search_clicked())
        ttk.Button(input_row, text="Adicionar", command=self._add_prefix, width=10).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        list_container = ttk.Frame(left_frame)
        list_container.pack(fill=tk.BOTH, expand=True)
        self.listbox_prefixes = tk.Listbox(
            list_container,
            selectmode=tk.SINGLE,
            activestyle="dotbox",
            font=("Segoe UI", 9),
            exportselection=False,
        )
        list_scroll = ttk.Scrollbar(list_container, orient=tk.VERTICAL, command=self.listbox_prefixes.yview)
        self.listbox_prefixes.configure(yscrollcommand=list_scroll.set)
        self.listbox_prefixes.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        list_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox_prefixes.bind("<<ListboxSelect>>", self._on_prefix_selected)
        self.listbox_prefixes.bind("<Double-Button-1>", lambda _e: self._on_search_clicked())

        list_btns = ttk.Frame(left_frame)
        list_btns.pack(fill=tk.X, pady=(6, 8))
        ttk.Button(list_btns, text="Remover Selecionada", command=self._remove_prefix).pack(side=tk.LEFT)
        ttk.Button(list_btns, text="Limpar Histórico", command=self._clear_history).pack(side=tk.RIGHT)

        ttk.Checkbutton(
            left_frame,
            text="Ignorar torrents já baixados (histórico)",
            variable=self.var_skip_downloaded,
            command=self._save_config,
        ).pack(anchor=tk.W, pady=(0, 8))

        # Action buttons
        self.btn_search = ttk.Button(
            left_frame,
            text="Pesquisar Prefixo",
            style="Action.TButton",
            command=self._on_search_clicked,
        )
        self.btn_search.pack(fill=tk.X, pady=2)

        self.btn_download_latest = ttk.Button(
            left_frame,
            text="Baixar Mais Atual (Prefixo Atual)",
            style="Primary.TButton",
            command=self._on_download_latest_clicked,
        )
        self.btn_download_latest.pack(fill=tk.X, pady=2)

        self.btn_download_all = ttk.Button(
            left_frame,
            text="Baixar Mais Atual (Todas as Séries)",
            style="Action.TButton",
            command=self._on_download_all_clicked,
        )
        self.btn_download_all.pack(fill=tk.X, pady=2)

        # --- Right panel: Search Results ---
        right_frame = ttk.LabelFrame(paned, text="Torrents Encontrados (Mais atual primeiro)", padding=8)
        paned.add(right_frame, weight=4)

        # Open filter bar (live filter by supplier/text, e.g. MeGusta)
        filter_bar = ttk.Frame(right_frame)
        filter_bar.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(filter_bar, text="Filtro aberto (fornecedor/texto):").pack(side=tk.LEFT, padx=(0, 6))
        self.entry_open_filter = ttk.Entry(filter_bar, textvariable=self.var_open_filter)
        self.entry_open_filter.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(
            filter_bar,
            text="Limpar",
            width=8,
            command=lambda: self.var_open_filter.set(""),
        ).pack(side=tk.LEFT, padx=(6, 0))

        filter_hint_row = ttk.Frame(right_frame)
        filter_hint_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(
            filter_hint_row,
            text="Ex: MeGusta, AFG, x265, 1080p (filtra a tabela em tempo real e aplica-se ao download)",
            style="Subtle.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Label(
            filter_hint_row,
            textvariable=self.var_results_summary,
            style="Subtle.TLabel",
        ).pack(side=tk.RIGHT)

        tree_container = ttk.Frame(right_frame)
        tree_container.pack(fill=tk.BOTH, expand=True)

        columns = ("sel", "title", "ep", "date", "size", "seeds")
        self.tree = ttk.Treeview(tree_container, columns=columns, show="headings", selectmode="none")
        self.tree.heading("sel", text="Sel.")
        self.tree.heading("title", text="Título / Ficheiro")
        self.tree.heading("ep", text="Ep.")
        self.tree.heading("date", text="Data")
        self.tree.heading("size", text="Tamanho")
        self.tree.heading("seeds", text="Seeds")

        self.tree.column("sel", width=40, minwidth=36, stretch=False, anchor=tk.CENTER)
        self.tree.column("title", width=340, minwidth=200, anchor=tk.W)
        self.tree.column("ep", width=65, minwidth=55, anchor=tk.CENTER)
        self.tree.column("date", width=115, minwidth=105, anchor=tk.CENTER)
        self.tree.column("size", width=78, minwidth=65, anchor=tk.E)
        self.tree.column("seeds", width=55, minwidth=45, anchor=tk.CENTER)

        self.tree.tag_configure("latest", background="#e8f5e9")
        self.tree.tag_configure("checked", background="#dbeafe")

        tree_scroll_y = ttk.Scrollbar(tree_container, orient=tk.VERTICAL, command=self.tree.yview)
        tree_scroll_x = ttk.Scrollbar(right_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=tree_scroll_y.set, xscrollcommand=tree_scroll_x.set)

        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        tree_scroll_x.pack(fill=tk.X)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Control-a>", self._select_all_results)
        self.tree.bind("<Control-A>", self._select_all_results)

        res_btns = ttk.Frame(right_frame)
        res_btns.pack(fill=tk.X, pady=(6, 0))
        self.btn_download_selected = ttk.Button(
            res_btns,
            text="Baixar Selecionados (0)",
            style="Primary.TButton",
            command=self._on_download_selected_row,
        )
        self.btn_download_selected.pack(side=tk.LEFT)
        ttk.Button(
            res_btns,
            text="Selecionar Todos",
            command=self._select_all_results,
        ).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(
            res_btns,
            text="Limpar Seleção",
            command=self._clear_results_selection,
        ).pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(
            right_frame,
            text="Dica: clique numa linha para marcar/desmarcar (☑ / ☐). Apenas os torrents marcados com ☑ serão baixados.",
            style="Subtle.TLabel",
        ).pack(anchor=tk.W, pady=(4, 0))

        # --- Bottom panel: Activity Log ---
        log_frame = ttk.LabelFrame(outer, text="Registo de Atividade", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=False)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            height=8,
            state=tk.DISABLED,
            font=("Consolas", 9),
            wrap=tk.WORD,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # Status bar
        status_bar = ttk.Frame(outer)
        status_bar.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(status_bar, textvariable=self.var_status).pack(side=tk.LEFT)
        self.progress = ttk.Progressbar(status_bar, mode="indeterminate", length=180)
        self.progress.pack(side=tk.RIGHT)

    # --- Helpers & Config ---

    def _save_config(self) -> None:
        self.config.dest_dir = self.var_dest_dir.get().strip() or DEFAULT_DEST_DIR
        self.config.base_url = self.var_base_url.get().strip() or DEFAULT_BASE_URL
        self.config.quality_filter = self.var_quality.get().strip() or "Qualquer"
        self.config.open_filter = self.var_open_filter.get().strip()
        self.config.skip_downloaded = bool(self.var_skip_downloaded.get())
        self.config.save()

    def _refresh_prefix_listbox(self) -> None:
        self.listbox_prefixes.delete(0, tk.END)
        for p in self.config.prefixes:
            self.listbox_prefixes.insert(tk.END, p)

    def _log(self, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{ts}] {message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _enqueue_log(self, message: str) -> None:
        self._ui_queue.put(("log", message))

    def _set_busy(self, busy: bool, status_text: str = "") -> None:
        self.busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for btn in (
            self.btn_search,
            self.btn_download_latest,
            self.btn_download_all,
            self.btn_download_selected,
        ):
            btn.configure(state=state)
        if busy:
            self.progress.start(10)
            if status_text:
                self.var_status.set(status_text)
        else:
            self.progress.stop()
            self.var_status.set(status_text or "Pronto.")

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "results":
                    self._populate_results(payload)
                elif kind == "uncheck_keys":
                    for k in payload:
                        self.checked_keys.discard(k)
                    self._refresh_all_check_visuals()
                elif kind == "done":
                    status_msg, popup = payload
                    self._set_busy(False, status_msg)
                    if popup:
                        level, title, body = popup
                        if level == "info":
                            messagebox.showinfo(title, body)
                        elif level == "warning":
                            messagebox.showwarning(title, body)
                        elif level == "error":
                            messagebox.showerror(title, body)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _populate_results(self, all_items: list[TorrentItem]) -> None:
        self.all_fetched_results = list(all_items)
        # Clear any previous checkmarks when new search results arrive
        self.checked_keys.clear()
        self._apply_live_filters()

    def _apply_live_filters(self) -> None:
        quality = self.var_quality.get().strip() or "Qualquer"
        open_filter = self.var_open_filter.get().strip()
        filtered = filter_torrents(
            self.all_fetched_results,
            quality_filter=quality,
            open_filter=open_filter,
        )
        self.current_results = filtered

        # Only keep checkmarks for torrents still visible after filtering
        visible_keys = {item.unique_key for item in filtered}
        self.checked_keys.intersection_update(visible_keys)

        for row in self.tree.get_children():
            self.tree.delete(row)
        for idx, item in enumerate(filtered):
            is_checked = item.unique_key in self.checked_keys
            mark = "☑" if is_checked else "☐"
            tags = ("checked",) if is_checked else (("latest",) if idx == 0 else ())
            self.tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(mark, item.title, item.episode_code, item.date_str, item.size_str, item.seeds),
                tags=tags,
            )

        total = len(self.all_fetched_results)
        shown = len(filtered)
        if total == 0:
            self.var_results_summary.set("")
        elif shown == total:
            self.var_results_summary.set(f"{shown} torrent(s)")
        else:
            self.var_results_summary.set(f"A mostrar {shown} de {total}")
        self._update_selected_button_label()

    def _refresh_row_check_visual(self, idx: int) -> None:
        if idx < 0 or idx >= len(self.current_results):
            return
        iid = str(idx)
        if not self.tree.exists(iid):
            return
        item = self.current_results[idx]
        is_checked = item.unique_key in self.checked_keys
        mark = "☑" if is_checked else "☐"
        tags = ("checked",) if is_checked else (("latest",) if idx == 0 else ())
        self.tree.item(
            iid,
            values=(mark, item.title, item.episode_code, item.date_str, item.size_str, item.seeds),
            tags=tags,
        )

    def _refresh_all_check_visuals(self) -> None:
        for idx in range(len(self.current_results)):
            self._refresh_row_check_visual(idx)
        self._update_selected_button_label()

    def _on_tree_click(self, event) -> str | None:
        if self.busy:
            return "break"
        region = self.tree.identify_region(event.x, event.y)
        if region not in ("cell", "tree"):
            return None
        iid = self.tree.identify_row(event.y)
        if not iid:
            return None
        try:
            idx = int(iid)
        except ValueError:
            return None
        if 0 <= idx < len(self.current_results):
            item_key = self.current_results[idx].unique_key
            if item_key in self.checked_keys:
                self.checked_keys.remove(item_key)
            else:
                self.checked_keys.add(item_key)
            self._refresh_row_check_visual(idx)
            self._update_selected_button_label()
        return "break"

    def _get_checked_items(self) -> list[TorrentItem]:
        seen: set[str] = set()
        selected: list[TorrentItem] = []
        for item in self.current_results:
            if item.unique_key in self.checked_keys and item.unique_key not in seen:
                seen.add(item.unique_key)
                selected.append(item)
        return selected

    def _update_selected_button_label(self) -> None:
        count = len(self._get_checked_items())
        if count <= 0:
            self.btn_download_selected.configure(text="Baixar Selecionados (0)")
        elif count == 1:
            self.btn_download_selected.configure(text="Baixar Selecionado (1)")
        else:
            self.btn_download_selected.configure(text=f"Baixar Selecionados ({count})")

    def _select_all_results(self, _event=None):
        if self.busy:
            return "break"
        for item in self.current_results:
            self.checked_keys.add(item.unique_key)
        self._refresh_all_check_visuals()
        return "break"

    def _clear_results_selection(self) -> None:
        if self.busy:
            return
        self.checked_keys.clear()
        self._refresh_all_check_visuals()

    # --- UI Events ---

    def _browse_dest_dir(self) -> None:
        initial = self.var_dest_dir.get().strip() or DEFAULT_DEST_DIR
        chosen = filedialog.askdirectory(initialdir=initial if Path(initial).exists() else None)
        if chosen:
            self.var_dest_dir.set(chosen)
            self._save_config()

    def _open_dest_dir(self) -> None:
        dest = Path(self.var_dest_dir.get().strip() or DEFAULT_DEST_DIR)
        try:
            dest.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(dest))
        except Exception as e:
            messagebox.showerror("Erro", f"Não foi possível abrir a pasta:\n{dest}\n\n{e}")

    def _add_prefix(self) -> None:
        prefix = self.var_prefix_input.get().strip()
        if not prefix:
            return
        if all(p.lower() != prefix.lower() for p in self.config.prefixes):
            self.config.prefixes.append(prefix)
            self._save_config()
            self._refresh_prefix_listbox()
            self._log(f"Prefixo adicionado à lista: '{prefix}'")
        else:
            self._log(f"Prefixo já está na lista: '{prefix}'")

    def _remove_prefix(self) -> None:
        sel = self.listbox_prefixes.curselection()
        if not sel:
            return
        idx = sel[0]
        removed = self.config.prefixes.pop(idx)
        self._save_config()
        self._refresh_prefix_listbox()
        self._log(f"Prefixo removido: '{removed}'")

    def _on_prefix_selected(self, _event=None) -> None:
        sel = self.listbox_prefixes.curselection()
        if sel:
            self.var_prefix_input.set(self.config.prefixes[sel[0]])

    def _clear_history(self) -> None:
        count = self.history.count()
        if count == 0:
            messagebox.showinfo("Histórico", "O histórico de downloads já está vazio.")
            return
        if messagebox.askyesno(
            "Limpar Histórico",
            f"Deseja limpar os {count} registo(s) do histórico de torrents baixados?",
        ):
            self.history.clear()
            self._log("Histórico de downloads limpo.")

    def _get_active_prefix(self) -> str:
        p = self.var_prefix_input.get().strip()
        if p:
            return p
        sel = self.listbox_prefixes.curselection()
        if sel:
            return self.config.prefixes[sel[0]]
        return ""

    def _make_client(self) -> EZTVClient:
        self._save_config()
        return EZTVClient(
            base_url=self.config.base_url,
            log_callback=self._enqueue_log,
        )

    def _on_search_clicked(self) -> None:
        if self.busy:
            return
        prefix = self._get_active_prefix()
        if not prefix:
            messagebox.showwarning("Prefixo em falta", "Introduza ou selecione um prefixo de série.")
            return

        client = self._make_client()
        quality = self.config.quality_filter
        open_filter = self.config.open_filter
        self._set_busy(True, f"A pesquisar '{prefix}'...")

        def worker():
            try:
                all_results = client.search_prefix(prefix, apply_filters=False)
                self._ui_queue.put(("results", all_results))
                filtered = filter_torrents(all_results, quality_filter=quality, open_filter=open_filter)
                if filtered:
                    extra = f" (de {len(all_results)} totais)" if len(filtered) != len(all_results) else ""
                    self._enqueue_log(
                        f"Encontrados {len(filtered)} torrent(s){extra}. "
                        f"Mais atual: {filtered[0].title} ({filtered[0].date_str})"
                    )
                    self._ui_queue.put(("done", (f"{len(filtered)} torrent(s) exibido(s){extra}.", None)))
                elif all_results:
                    msg = (
                        f"Foram encontrados {len(all_results)} torrent(s) para '{prefix}', "
                        f"mas nenhum corresponde ao filtro atual."
                    )
                    self._enqueue_log(msg)
                    self._ui_queue.put(("done", ("0 resultados após filtro.", ("warning", "Filtro sem resultados", msg))))
                else:
                    self._enqueue_log(f"Nenhum torrent encontrado para '{prefix}'.")
                    self._ui_queue.put(
                        (
                            "done",
                            (
                                "Nenhum resultado.",
                                ("warning", "Sem resultados", f"Nenhum torrent encontrado para:\n{prefix}"),
                            ),
                        )
                    )
            except Exception as e:
                self._enqueue_log(f"ERRO na pesquisa: {e}")
                self._ui_queue.put(("done", ("Erro na pesquisa.", ("error", "Erro", str(e)))))

        threading.Thread(target=worker, daemon=True).start()

    def _on_download_latest_clicked(self) -> None:
        if self.busy:
            return
        prefix = self._get_active_prefix()
        if not prefix:
            messagebox.showwarning("Prefixo em falta", "Introduza ou selecione um prefixo de série.")
            return

        client = self._make_client()
        dest_dir = self.config.dest_dir
        quality = self.config.quality_filter
        open_filter = self.config.open_filter
        skip = self.config.skip_downloaded
        self._set_busy(True, f"A procurar e baixar mais atual de '{prefix}'...")

        def worker():
            try:
                all_results = client.search_prefix(prefix, apply_filters=False)
                self._ui_queue.put(("results", all_results))
                results = filter_torrents(all_results, quality_filter=quality, open_filter=open_filter)
                if not results:
                    detail = f"Nenhum torrent encontrado para:\n{prefix}"
                    if open_filter:
                        detail += f"\n\nFiltro aberto ativo: {open_filter}"
                    self._ui_queue.put(
                        (
                            "done",
                            (
                                "Nenhum resultado.",
                                ("warning", "Sem resultados", detail),
                            ),
                        )
                    )
                    return

                latest = results[0]
                if skip and latest.hash_is_reliable and self.history.contains(latest.info_hash):
                    msg = f"O torrent mais atual já foi baixado anteriormente:\n{latest.title}"
                    self._enqueue_log("Ignorado (já no histórico): " + latest.title)
                    self._ui_queue.put(("done", ("Já baixado anteriormente.", ("info", "Já Baixado", msg))))
                    return

                saved = client.download_torrent_file(latest, dest_dir=dest_dir, overwrite=True)
                self.history.record(latest.info_hash, latest.title, str(saved))
                self._ui_queue.put(
                    (
                        "done",
                        (
                            f"Baixado: {saved.name}",
                            ("info", "Download Concluído", f"Torrent mais atual guardado em:\n{saved}"),
                        ),
                    )
                )
            except Exception as e:
                self._enqueue_log(f"ERRO no download: {e}")
                self._ui_queue.put(("done", ("Erro no download.", ("error", "Erro", str(e)))))

        threading.Thread(target=worker, daemon=True).start()

    def _on_download_all_clicked(self) -> None:
        if self.busy:
            return
        prefixes = list(self.config.prefixes)
        if not prefixes:
            messagebox.showwarning("Lista vazia", "Adicione pelo menos um prefixo de série à lista.")
            return

        client = self._make_client()
        dest_dir = self.config.dest_dir
        quality = self.config.quality_filter
        open_filter = self.config.open_filter
        skip = self.config.skip_downloaded
        self._set_busy(True, f"A verificar {len(prefixes)} série(s)...")

        def worker():
            downloaded: list[str] = []
            skipped: list[str] = []
            failed: list[str] = []

            for prefix in prefixes:
                self._enqueue_log(f"--- Série: {prefix} ---")
                try:
                    results = client.search_prefix(
                        prefix,
                        quality_filter=quality,
                        open_filter=open_filter,
                    )
                    if not results:
                        failed.append(f"{prefix}: nenhum torrent encontrado")
                        continue
                    latest = results[0]
                    if skip and latest.hash_is_reliable and self.history.contains(latest.info_hash):
                        self._enqueue_log(f"Ignorado (já baixado): {latest.title}")
                        skipped.append(latest.title)
                        continue
                    saved = client.download_torrent_file(latest, dest_dir=dest_dir, overwrite=True)
                    self.history.record(latest.info_hash, latest.title, str(saved))
                    downloaded.append(saved.name)
                except Exception as e:
                    self._enqueue_log(f"ERRO em '{prefix}': {e}")
                    failed.append(f"{prefix}: {e}")

            summary_lines = [
                f"Baixados: {len(downloaded)}",
                f"Ignorados (histórico): {len(skipped)}",
                f"Sem resultado / Erros: {len(failed)}",
                f"\nPasta: {dest_dir}",
            ]
            if downloaded:
                summary_lines.append("\nFicheiros guardados:\n• " + "\n• ".join(downloaded))
            if failed:
                summary_lines.append("\nAvisos:\n• " + "\n• ".join(failed))

            self._ui_queue.put(
                (
                    "done",
                    (
                        f"Concluído: {len(downloaded)} baixado(s), {len(skipped)} ignorado(s), {len(failed)} erro(s).",
                        ("info", "Resumo de Downloads", "\n".join(summary_lines)),
                    ),
                )
            )

        threading.Thread(target=worker, daemon=True).start()

    def _on_download_selected_row(self) -> None:
        if self.busy:
            return
        selected_items = self._get_checked_items()
        if not selected_items:
            messagebox.showwarning(
                "Seleção",
                "Marque primeiro um ou mais torrents na tabela (clique na linha para marcar ☑).",
            )
            return

        client = self._make_client()
        dest_dir = self.config.dest_dir
        total_sel = len(selected_items)

        if total_sel > 1:
            preview = "\n• ".join(item.title for item in selected_items[:15])
            extra = f"\n... e mais {total_sel - 15} ficheiro(s)." if total_sel > 15 else ""
            confirmed = messagebox.askyesno(
                "Confirmar Download",
                f"Vai baixar exatamente {total_sel} ficheiro(s) selecionado(s) para:\n"
                f"{dest_dir}\n\n• {preview}{extra}\n\nDeseja continuar?",
            )
            if not confirmed:
                return

        if total_sel == 1:
            self._set_busy(True, f"A baixar '{selected_items[0].title}'...")
        else:
            self._set_busy(True, f"A baixar {total_sel} torrents selecionados...")

        def worker():
            downloaded: list[str] = []
            downloaded_keys: list[str] = []
            failed: list[str] = []

            for pos, item in enumerate(selected_items, start=1):
                if total_sel > 1:
                    self._enqueue_log(f"[{pos}/{total_sel}] A baixar: {item.title}")
                try:
                    saved = client.download_torrent_file(item, dest_dir=dest_dir, overwrite=True)
                    self.history.record(item.info_hash, item.title, str(saved))
                    downloaded.append(str(saved))
                    downloaded_keys.append(item.unique_key)
                except Exception as e:
                    self._enqueue_log(f"ERRO ao baixar '{item.title}': {e}")
                    failed.append(f"{item.title}: {e}")

            if downloaded_keys:
                self._ui_queue.put(("uncheck_keys", downloaded_keys))

            if total_sel == 1:
                if downloaded:
                    saved_path = Path(downloaded[0])
                    self._ui_queue.put(
                        (
                            "done",
                            (
                                f"Baixado: {saved_path.name}",
                                ("info", "Download Concluído", f"Torrent guardado em:\n{saved_path}"),
                            ),
                        )
                    )
                else:
                    self._ui_queue.put(
                        ("done", ("Erro no download.", ("error", "Erro", failed[0] if failed else "Erro desconhecido.")))
                    )
                return

            summary_lines = [
                f"Baixados com sucesso: {len(downloaded)} de {total_sel}",
                f"Erros: {len(failed)}",
                f"\nPasta: {dest_dir}",
            ]
            if downloaded:
                names = [Path(p).name for p in downloaded]
                summary_lines.append("\nFicheiros guardados:\n• " + "\n• ".join(names))
            if failed:
                summary_lines.append("\nErros:\n• " + "\n• ".join(failed))

            level = "info" if not failed else ("warning" if downloaded else "error")
            self._ui_queue.put(
                (
                    "done",
                    (
                        f"Concluído: {len(downloaded)} baixado(s), {len(failed)} erro(s).",
                        (level, "Resumo de Downloads", "\n".join(summary_lines)),
                    ),
                )
            )

        threading.Thread(target=worker, daemon=True).start()

    def _on_close(self) -> None:
        self._save_config()
        self.root.destroy()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="EZTVDownloader.exe",
        description="Pesquisa séries em https://eztvx.to por prefixo e descarrega o .torrent mais atual.",
    )
    parser.add_argument(
        "positional_prefixes",
        nargs="*",
        help='Prefixo(s) da série até temporada ou episódio (ex: "The Curse of Oak Island S01E23").',
    )
    parser.add_argument(
        "-p",
        "--prefix",
        action="append",
        help='Prefixo da série a pesquisar (ex: "The Curse of Oak Island S01E23"). Pode repetir.',
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Baixa o torrent mais atual para todas as séries guardadas em config.json.",
    )
    parser.add_argument(
        "-d",
        "--dest",
        help=f"Pasta de destino dos ficheiros .torrent (por defeito: {DEFAULT_DEST_DIR}).",
    )
    parser.add_argument(
        "-q",
        "--quality",
        help="Filtro opcional de qualidade (Qualquer, 1080p, 720p, 480p, x265/HEVC).",
    )
    parser.add_argument(
        "-f",
        "--filter",
        dest="open_filter",
        default=None,
        help='Filtro aberto por fornecedor ou texto livre (ex: "MeGusta" ou "MeGusta 1080p").',
    )
    parser.add_argument(
        "--site",
        help=f"URL base do EZTV (por defeito: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--skip-downloaded",
        action="store_true",
        help="Ignora torrents cujo hash já está no history.json.",
    )
    parser.add_argument(
        "--list",
        dest="list_only",
        action="store_true",
        help="Apenas lista os torrents encontrados sem descarregar.",
    )
    return parser


def main() -> int:
    # If launched with CLI flags/args, run headless CLI mode; otherwise launch GUI
    if len(sys.argv) > 1:
        _attach_parent_console_if_needed()
        parser = build_arg_parser()
        args = parser.parse_args()
        if args.positional_prefixes or args.prefix or args.all:
            return run_cli(args)

    _enable_windows_dpi_awareness()
    root = tk.Tk()
    EZTVDownloaderApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
