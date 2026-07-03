"""Modern dark-mode desktop GUI for ContactHarvester (customtkinter).

Lead-intelligence oriented: results are ranked by a 0-100 lead quality score,
a live statistics strip summarizes the run, quick filters isolate decision
makers / HR / verified / companies / country / topic, and a preview panel
shows the selected contact together with its company profile.

Worker callbacks never touch Tk directly: they push onto thread-safe queues
the GUI drains on a periodic ``after`` timer.
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

from ..core.analytics import Analytics
from ..core.config import Config, load_config
from ..core.models import Company, Contact, ContactPriority, PageType, ValidationStatus
from ..core.pipeline import Callbacks, HarvestController, Progress
from ..export.exporters import export_company_json, export_contacts
from ..utils.logging_conf import get_logger, get_queue_handler
from ..utils.normalize import registered_domain

log = get_logger("ui")

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")

_COLUMNS = [
    ("contact_score", "Score", 60),
    ("name", "Name", 150),
    ("position", "Position", 140),
    ("priority", "Priority", 110),
    ("email", "Email", 210),
    ("validation_confidence", "Confidence", 90),
    ("phone", "Phone", 110),
    ("organization", "Company", 130),
    ("page_type", "Page", 80),
]

_PRIORITY_LABELS = {
    ContactPriority.DECISION_MAKER: "Decision Maker",
    ContactPriority.HR_TALENT: "HR / Talent",
    ContactPriority.BUSINESS: "Biz Dev",
    ContactPriority.RELEVANT: "Relevant",
    ContactPriority.GENERIC: "Generic",
    ContactPriority.LOW: "Low",
}


class ContactHarvesterApp(ctk.CTk):
    """Top-level application window."""

    def __init__(self, cfg: Config | None = None) -> None:
        super().__init__()
        self.cfg = cfg or load_config()
        self.cfg.ensure_dirs()

        self.title("ContactHarvester — lead intelligence")
        self.geometry("1420x860")
        self.minsize(1120, 700)

        self._contact_q: "queue.Queue[object]" = queue.Queue()
        self._status_q: "queue.Queue[str]" = queue.Queue()
        self._progress: Progress = Progress()
        self._progress_lock = threading.Lock()

        self._all_contacts: list[Contact] = []
        self._companies: dict[str, Company] = {}
        self._analytics: Analytics = Analytics()
        self._row_to_contact: dict[str, Contact] = {}
        self.controller: HarvestController | None = None

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_main()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, self._poll)

    # =================================================================
    # Sidebar
    # =================================================================
    def _build_sidebar(self) -> None:
        bar = ctk.CTkScrollableFrame(self, width=290, corner_radius=0,
                                     label_text="")
        bar.grid(row=0, column=0, sticky="nsew")

        ctk.CTkLabel(bar, text="ContactHarvester",
                     font=ctk.CTkFont(size=20, weight="bold")).pack(
            anchor="w", padx=16, pady=(14, 0))
        ctk.CTkLabel(bar, text="Lead intelligence • free • offline-capable",
                     font=ctk.CTkFont(size=11), text_color="#8a8a8a").pack(
            anchor="w", padx=16, pady=(0, 12))

        ctk.CTkLabel(bar, text="Search query", anchor="w").pack(fill="x", padx=16)
        self.query_var = tk.StringVar()
        entry = ctk.CTkEntry(bar, textvariable=self.query_var,
                             placeholder_text='e.g. "robotics startups India"')
        entry.pack(fill="x", padx=16, pady=(2, 6))
        entry.bind("<Return>", lambda _e: self._start())

        self.resume_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(bar, text="Resume unfinished job",
                        variable=self.resume_var).pack(anchor="w", padx=16, pady=(0, 8))

        self.start_btn = ctk.CTkButton(bar, text="▶  Start", command=self._start)
        self.start_btn.pack(fill="x", padx=16, pady=3)

        ctrl = ctk.CTkFrame(bar, fg_color="transparent")
        ctrl.pack(fill="x", padx=16, pady=3)
        ctrl.grid_columnconfigure((0, 1, 2), weight=1)
        self.pause_btn = ctk.CTkButton(ctrl, text="Pause", width=60,
                                       command=self._pause, state="disabled")
        self.pause_btn.grid(row=0, column=0, padx=2, sticky="ew")
        self.resume_btn = ctk.CTkButton(ctrl, text="Resume", width=60,
                                        command=self._resume, state="disabled")
        self.resume_btn.grid(row=0, column=1, padx=2, sticky="ew")
        self.cancel_btn = ctk.CTkButton(ctrl, text="Cancel", width=60,
                                        fg_color="#8B2E2E", hover_color="#A83333",
                                        command=self._cancel, state="disabled")
        self.cancel_btn.grid(row=0, column=2, padx=2, sticky="ew")

        # Quick filters
        ctk.CTkLabel(bar, text="Quick filters",
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(16, 2))
        self.qf_decision = tk.BooleanVar(value=False)
        self.qf_hr = tk.BooleanVar(value=False)
        self.qf_verified = tk.BooleanVar(value=False)
        self.qf_companies = tk.BooleanVar(value=False)
        self.qf_has_email = tk.BooleanVar(value=False)
        self.qf_hide_inferred = tk.BooleanVar(value=False)
        for text, var in [
            ("Only decision makers", self.qf_decision),
            ("Only HR / recruiters", self.qf_hr),
            ("Only verified emails", self.qf_verified),
            ("Only company pages", self.qf_companies),
            ("Has email only", self.qf_has_email),
            ("Hide inferred emails", self.qf_hide_inferred),
        ]:
            ctk.CTkSwitch(bar, text=text, variable=var,
                          command=self._apply_filters).pack(anchor="w", padx=16, pady=2)

        ctk.CTkLabel(bar, text="Min score", anchor="w").pack(fill="x", padx=16, pady=(8, 0))
        self.min_score = tk.IntVar(value=0)
        self.min_score_slider = ctk.CTkSlider(bar, from_=0, to=100, number_of_steps=20,
                                              variable=self.min_score,
                                              command=lambda _v: self._apply_filters())
        self.min_score_slider.pack(fill="x", padx=16, pady=(0, 2))
        self.min_score_label = ctk.CTkLabel(bar, text="0", text_color="#8a8a8a")
        self.min_score_label.pack(anchor="w", padx=16)

        ctk.CTkLabel(bar, text="Country contains", anchor="w").pack(fill="x", padx=16, pady=(6, 0))
        self.filter_country = tk.StringVar()
        self.filter_country.trace_add("write", lambda *_: self._apply_filters())
        ctk.CTkEntry(bar, textvariable=self.filter_country,
                     placeholder_text="e.g. Germany").pack(fill="x", padx=16, pady=(2, 4))

        ctk.CTkLabel(bar, text="Text / topic contains", anchor="w").pack(fill="x", padx=16)
        self.filter_text = tk.StringVar()
        self.filter_text.trace_add("write", lambda *_: self._apply_filters())
        ctk.CTkEntry(bar, textvariable=self.filter_text,
                     placeholder_text="e.g. AI, name, org").pack(fill="x", padx=16, pady=(2, 8))

        # Export
        ctk.CTkLabel(bar, text="Export",
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(12, 2))
        self.export_fmt = ctk.CTkOptionMenu(bar, values=["csv", "xlsx", "json", "sqlite"])
        self.export_fmt.set(self.cfg.export.default_format)
        self.export_fmt.pack(fill="x", padx=16, pady=2)
        ctk.CTkButton(bar, text="⇩  Export table", command=self._export).pack(
            fill="x", padx=16, pady=2)
        ctk.CTkButton(bar, text="⇩  Export nested JSON (company→contacts)",
                      command=self._export_nested).pack(fill="x", padx=16, pady=(2, 6))

        self.count_label = ctk.CTkLabel(bar, text="0 contacts", text_color="#8a8a8a")
        self.count_label.pack(anchor="w", padx=16, pady=(6, 12))

    # =================================================================
    # Main area
    # =================================================================
    def _build_main(self) -> None:
        main = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=12, pady=12)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(2, weight=1)

        # Progress row
        top = ctk.CTkFrame(main)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        top.grid_columnconfigure(0, weight=1)
        self.status_label = ctk.CTkLabel(top, text="Idle. Enter a query and press Start.",
                                         anchor="w")
        self.status_label.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 2))
        self.progress_bar = ctk.CTkProgressBar(top)
        self.progress_bar.set(0.0)
        self.progress_bar.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))

        # Stats strip
        self._build_stats(main)

        # Tabs
        self.tabs = ctk.CTkTabview(main)
        self.tabs.grid(row=2, column=0, sticky="nsew")
        self.tabs.add("Results")
        self.tabs.add("Companies")
        self.tabs.add("Live Logs")
        self.tabs.add("Settings")
        self._build_results_tab(self.tabs.tab("Results"))
        self._build_companies_tab(self.tabs.tab("Companies"))
        self._build_logs_tab(self.tabs.tab("Live Logs"))
        self._build_settings_tab(self.tabs.tab("Settings"))

    def _build_stats(self, parent) -> None:
        strip = ctk.CTkFrame(parent)
        strip.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self._stat_labels: dict[str, ctk.CTkLabel] = {}
        cards = [
            ("contacts_found", "Contacts"),
            ("decision_makers", "Decision Makers"),
            ("companies_discovered", "Companies"),
            ("verified_emails", "Verified"),
            ("inferred_emails", "Inferred"),
            ("avg_contact_score", "Avg Score"),
            ("validation_success_rate", "Valid %"),
            ("duplicates_removed", "Dedup −"),
        ]
        for i, (key, label) in enumerate(cards):
            strip.grid_columnconfigure(i, weight=1)
            card = ctk.CTkFrame(strip, corner_radius=8)
            card.grid(row=0, column=i, padx=4, pady=6, sticky="ew")
            val = ctk.CTkLabel(card, text="0",
                               font=ctk.CTkFont(size=18, weight="bold"))
            val.pack(pady=(8, 0))
            ctk.CTkLabel(card, text=label, font=ctk.CTkFont(size=10),
                         text_color="#8a8a8a").pack(pady=(0, 8))
            self._stat_labels[key] = val

    def _build_results_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=3)
        parent.grid_columnconfigure(1, weight=2)
        parent.grid_rowconfigure(0, weight=1)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("CH.Treeview", background="#242424", foreground="#e6e6e6",
                        fieldbackground="#242424", rowheight=26, borderwidth=0)
        style.configure("CH.Treeview.Heading", background="#2f2f2f",
                        foreground="#ffffff", relief="flat")
        style.map("CH.Treeview", background=[("selected", "#1f6aa5")])

        frame = tk.Frame(parent, bg="#242424")
        frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(0, weight=1)

        cols = [c[0] for c in _COLUMNS]
        self.tree = ttk.Treeview(frame, columns=cols, show="headings", style="CH.Treeview")
        for key, title, width in _COLUMNS:
            self.tree.heading(key, text=title, command=lambda k=key: self._sort_by(k))
            anchor = "center" if key == "contact_score" else "w"
            self.tree.column(key, width=width, anchor=anchor)
        self.tree.tag_configure("elite", foreground="#5fd18a")      # score >= 70
        self.tree.tag_configure("good", foreground="#e6e6e6")       # 40-69
        self.tree.tag_configure("weak", foreground="#9a9a9a")       # < 40
        self.tree.tag_configure("inferred", foreground="#e0a34a")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        self._sort_reverse: dict[str, bool] = {}

        # Preview panel
        self.preview = ctk.CTkTextbox(parent, wrap="word",
                                      font=ctk.CTkFont(family="Consolas", size=12))
        self.preview.grid(row=0, column=1, sticky="nsew")
        self.preview.insert("end", "Select a contact to preview its details "
                                   "and company profile.")
        self.preview.configure(state="disabled")

    def _build_companies_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        self.company_box = ctk.CTkTextbox(parent, wrap="word",
                                          font=ctk.CTkFont(family="Consolas", size=12))
        self.company_box.grid(row=0, column=0, sticky="nsew")
        self.company_box.configure(state="disabled")

    def _build_logs_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        self.log_box = ctk.CTkTextbox(parent, font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=0, column=0, sticky="nsew")
        self.log_box.configure(state="disabled")
        ctk.CTkButton(parent, text="Clear logs", width=100,
                      command=self._clear_logs).grid(row=1, column=0, sticky="w", pady=(6, 0))

    def _build_settings_tab(self, parent) -> None:
        parent.grid_columnconfigure(1, weight=1)
        self._setting_vars: dict[str, tk.Variable] = {}

        def row(r, label, key, value, kind="str"):
            ctk.CTkLabel(parent, text=label, anchor="w").grid(
                row=r, column=0, padx=(14, 8), pady=5, sticky="w")
            if kind == "bool":
                var = tk.BooleanVar(value=bool(value))
                ctk.CTkSwitch(parent, text="", variable=var).grid(
                    row=r, column=1, padx=8, pady=5, sticky="w")
            else:
                var = tk.StringVar(value=str(value))
                ctk.CTkEntry(parent, textvariable=var, width=260).grid(
                    row=r, column=1, padx=8, pady=5, sticky="w")
            self._setting_vars[key] = var

        n, s, e, cr = self.cfg.network, self.cfg.search, self.cfg.email, self.cfg.crawl
        row(0, "Request timeout (s)", "network.timeout", n.timeout)
        row(1, "Max retries", "network.max_retries", n.max_retries)
        row(2, "Rate limit / domain (s)", "network.rate_limit_per_domain",
            n.rate_limit_per_domain)
        row(3, "Concurrency", "network.global_concurrency", n.global_concurrency)
        row(4, "Respect robots.txt", "network.respect_robots", n.respect_robots, "bool")
        row(5, "Results per engine", "search.results_per_engine", s.results_per_engine)
        row(6, "Max sites to visit", "search.max_sites_to_visit", s.max_sites_to_visit)
        row(7, "Crawl depth", "search.crawl_depth", s.crawl_depth)
        row(8, "Rank search results", "search.rank_results", s.rank_results, "bool")
        row(9, "Company pages only", "crawl.company_pages_only", cr.company_pages_only, "bool")
        row(10, "Validate emails", "email.validate", e.validate, "bool")
        row(11, "SMTP handshake check", "email.smtp_check", e.smtp_check, "bool")
        row(12, "Infer email patterns", "email.infer_patterns", e.infer_patterns, "bool")
        ctk.CTkButton(parent, text="Save settings", command=self._save_settings).grid(
            row=13, column=0, columnspan=2, padx=14, pady=16, sticky="w")

    # =================================================================
    # Run control
    # =================================================================
    def _start(self) -> None:
        query = self.query_var.get().strip()
        if not query:
            messagebox.showwarning("ContactHarvester", "Enter a search query first.")
            return
        if self.controller and self.controller.is_running:
            messagebox.showinfo("ContactHarvester", "A harvest is already running.")
            return

        self._clear_results()
        self.progress_bar.set(0.0)
        cbs = Callbacks(on_progress=self._cb_progress, on_contact=self._cb_contact,
                        on_status=self._cb_status, on_done=self._cb_done)
        self.controller = HarvestController(self.cfg, cbs)
        self.controller.start(query, resume=self.resume_var.get())

        self.start_btn.configure(state="disabled")
        for b in (self.pause_btn, self.resume_btn, self.cancel_btn):
            b.configure(state="normal")
        self.status_label.configure(text=f"Harvesting: {query}")

    def _pause(self) -> None:
        if self.controller:
            self.controller.pause()

    def _resume(self) -> None:
        if self.controller:
            self.controller.resume()

    def _cancel(self) -> None:
        if self.controller:
            self.controller.cancel()

    # --- worker callbacks (off UI thread) ------------------------------
    def _cb_progress(self, p: Progress) -> None:
        with self._progress_lock:
            self._progress = p

    def _cb_contact(self, c: Contact) -> None:
        self._contact_q.put(c)

    def _cb_status(self, s: str) -> None:
        self._status_q.put(s)

    def _cb_done(self, contacts: list[Contact]) -> None:
        self._contact_q.put(_DoneMarker(contacts))

    # =================================================================
    # Periodic poll
    # =================================================================
    def _poll(self) -> None:
        with self._progress_lock:
            p = self._progress
        if p.total_seen:
            self.progress_bar.set(min(1.0, p.fraction))

        last_status = None
        while True:
            try:
                last_status = self._status_q.get_nowait()
            except queue.Empty:
                break
        if last_status:
            self.status_label.configure(text=last_status)

        new_contacts = 0
        while True:
            try:
                item = self._contact_q.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _DoneMarker):
                self._all_contacts = item.contacts
                self._on_run_finished()
                self._apply_filters()
            else:
                self._all_contacts.append(item)
                new_contacts += 1
        if new_contacts:
            self._apply_filters()

        self.min_score_label.configure(text=str(self.min_score.get()))

        handler = get_queue_handler()
        if handler:
            lines = handler.drain(300)
            if lines:
                self.log_box.configure(state="normal")
                self.log_box.insert("end", "\n".join(lines) + "\n")
                self.log_box.see("end")
                self.log_box.configure(state="disabled")

        self.after(250, self._poll)

    def _on_run_finished(self) -> None:
        self.start_btn.configure(state="normal")
        for b in (self.pause_btn, self.resume_btn, self.cancel_btn):
            b.configure(state="disabled")
        self.progress_bar.set(1.0)
        if self.controller:
            self._companies = {c.domain: c for c in self.controller.get_companies()}
            self._analytics = self.controller.get_analytics()
        self._update_stats()
        self._render_companies()

    # =================================================================
    # Stats / companies rendering
    # =================================================================
    def _update_stats(self) -> None:
        a = self._analytics
        values = {
            "contacts_found": a.contacts_found or len(self._all_contacts),
            "decision_makers": a.decision_makers,
            "companies_discovered": a.companies_discovered or len(self._companies),
            "verified_emails": a.verified_emails,
            "inferred_emails": a.inferred_emails,
            "avg_contact_score": a.avg_contact_score,
            "validation_success_rate": f"{a.validation_success_rate}%",
            "duplicates_removed": a.duplicates_removed,
        }
        for key, lbl in self._stat_labels.items():
            lbl.configure(text=str(values.get(key, 0)))

    def _render_companies(self) -> None:
        self.company_box.configure(state="normal")
        self.company_box.delete("1.0", "end")
        if not self._companies:
            self.company_box.insert("end", "No company profiles yet.")
        for domain, co in sorted(self._companies.items()):
            self.company_box.insert("end", f"■ {co.name or domain}  ({domain})\n")
            if co.industry:
                self.company_box.insert("end", f"   Industry: {co.industry}\n")
            if co.country:
                self.company_box.insert("end", f"   Country:  {co.country}\n")
            if co.employee_estimate:
                self.company_box.insert("end", f"   Size:     {co.employee_estimate}\n")
            if co.technologies:
                self.company_box.insert("end",
                                        f"   Tech:     {', '.join(co.technologies[:8])}\n")
            if co.linkedin:
                self.company_box.insert("end", f"   LinkedIn: {co.linkedin}\n")
            if co.careers_url:
                self.company_box.insert("end", f"   Careers:  {co.careers_url}\n")
            if co.summary:
                self.company_box.insert("end", f"   Summary:  {co.summary}\n")
            self.company_box.insert("end", "\n")
        self.company_box.configure(state="disabled")

    # =================================================================
    # Table + preview
    # =================================================================
    def _clear_results(self) -> None:
        self._all_contacts = []
        self._companies = {}
        self._analytics = Analytics()
        self._clear_tree()

    def _clear_tree(self) -> None:
        self._row_to_contact.clear()
        for iid in self.tree.get_children():
            self.tree.delete(iid)

    def _visible_contacts(self) -> list[Contact]:
        country = self.filter_country.get().strip().lower()
        text = self.filter_text.get().strip().lower()
        min_s = self.min_score.get()
        out = []
        for c in self._all_contacts:
            if self.qf_has_email.get() and not c.email:
                continue
            if self.qf_hide_inferred.get() and c.inferred_email:
                continue
            if self.qf_decision.get() and c.priority != ContactPriority.DECISION_MAKER:
                continue
            if self.qf_hr.get() and c.priority != ContactPriority.HR_TALENT:
                continue
            if self.qf_verified.get() and c.email_status != ValidationStatus.VERIFIED:
                continue
            if self.qf_companies.get() and c.page_type != PageType.COMPANY:
                continue
            if c.contact_score < min_s:
                continue
            if country:
                loc = " ".join([c.location, c.organization]).lower()
                comp = self._companies.get(
                    registered_domain(c.website or c.organization or c.source_url))
                if comp and comp.country:
                    loc += " " + comp.country.lower()
                if country not in loc:
                    continue
            if text:
                hay = " ".join([c.name, c.position, c.email, c.organization,
                                c.location, c.department, c.source_url]).lower()
                if text not in hay:
                    continue
            out.append(c)
        return out

    def _apply_filters(self) -> None:
        self._clear_tree()
        visible = self._visible_contacts()
        for c in visible:
            if c.contact_score >= 70:
                tag = "elite"
            elif c.inferred_email:
                tag = "inferred"
            elif c.contact_score >= 40:
                tag = "good"
            else:
                tag = "weak"
            iid = self.tree.insert("", "end", tags=(tag,), values=(
                c.contact_score, c.name, c.position,
                _PRIORITY_LABELS.get(c.priority, c.priority.value),
                c.email + ("  (inf)" if c.inferred_email else ""),
                c.validation_confidence.value, c.phone,
                c.organization, c.page_type.value,
            ))
            self._row_to_contact[iid] = c
        self.count_label.configure(
            text=f"{len(visible)} / {len(self._all_contacts)} contacts")
        if not self._analytics.contacts_found:
            self._update_stats()

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        c = self._row_to_contact.get(sel[0])
        if not c:
            return

        lines = [
            f"LEAD QUALITY SCORE: {c.contact_score}/100",
            f"Priority: {_PRIORITY_LABELS.get(c.priority, c.priority.value)}",
            f"Reason:   {c.score_reason}",
            "",
            f"Name:       {c.name or '—'}",
            f"Position:   {c.position or '—'}",
            f"Department: {c.department or '—'}",
            f"Email:      {c.email or '—'}"
            + ("   [INFERRED]" if c.inferred_email else ""),
            f"Confidence: {c.validation_confidence.value} "
            f"(status: {c.email_status.value})",
            f"Phone:      {c.phone or '—'}",
            f"LinkedIn:   {c.linkedin or '—'}",
            f"Location:   {c.location or '—'}",
            f"Website:    {c.website or '—'}",
            f"Page type:  {c.page_type.value}",
            "",
            "Sources:",
        ]
        for s in (c.sources or [c.source_url]):
            if s:
                lines.append(f"  • {s}")

        domain = registered_domain(c.website or c.organization or c.source_url)
        company = self._companies.get(domain)
        if company:
            lines += [
                "",
                "── COMPANY ──────────────────────────────",
                f"Name:     {company.name or domain}",
                f"Industry: {company.industry or '—'}",
                f"Country:  {company.country or '—'}",
                f"Size:     {company.employee_estimate or '—'}",
                f"Tech:     {', '.join(company.technologies[:8]) or '—'}",
                f"LinkedIn: {company.linkedin or '—'}",
                f"Careers:  {company.careers_url or '—'}",
                "",
                "Summary:",
                company.summary or "—",
                "",
                f"Outreach: {company.outreach_reason or '—'}",
            ]
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("end", "\n".join(lines))
        self.preview.configure(state="disabled")

    def _sort_by(self, key: str) -> None:
        rev = self._sort_reverse.get(key, key == "contact_score")
        rows = [(self.tree.set(iid, key), iid) for iid in self.tree.get_children()]

        def sort_key(v):
            val = v[0]
            if key == "contact_score":
                try:
                    return int(val)
                except ValueError:
                    return 0
            return val.lower()

        rows.sort(key=sort_key, reverse=rev)
        for i, (_v, iid) in enumerate(rows):
            self.tree.move(iid, "", i)
        self._sort_reverse[key] = not rev

    # =================================================================
    # Export / settings / logs
    # =================================================================
    def _export(self) -> None:
        contacts = self._visible_contacts()
        if not contacts:
            messagebox.showinfo("ContactHarvester", "No contacts to export.")
            return
        fmt = self.export_fmt.get()
        ext = {"csv": ".csv", "xlsx": ".xlsx", "json": ".json", "sqlite": ".sqlite"}[fmt]
        path = filedialog.asksaveasfilename(
            title="Export contacts", defaultextension=ext,
            initialdir=str(self.cfg.export_path), initialfile=f"contacts{ext}",
            filetypes=[(fmt.upper(), f"*{ext}"), ("All files", "*.*")])
        if not path:
            return
        try:
            out = export_contacts(contacts, path, fmt)
            messagebox.showinfo("ContactHarvester",
                                f"Exported {len(contacts)} contacts:\n{out}")
        except Exception as exc:
            log.exception("Export failed")
            messagebox.showerror("ContactHarvester", f"Export failed:\n{exc}")

    def _export_nested(self) -> None:
        contacts = self._visible_contacts()
        if not contacts:
            messagebox.showinfo("ContactHarvester", "No contacts to export.")
            return
        path = filedialog.asksaveasfilename(
            title="Export nested JSON", defaultextension=".json",
            initialdir=str(self.cfg.export_path), initialfile="companies.json",
            filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            out = export_company_json(list(self._companies.values()), contacts, path)
            messagebox.showinfo("ContactHarvester", f"Exported nested JSON:\n{out}")
        except Exception as exc:
            log.exception("Nested export failed")
            messagebox.showerror("ContactHarvester", f"Export failed:\n{exc}")

    def _save_settings(self) -> None:
        def as_int(v, d):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return d

        def as_float(v, d):
            try:
                return float(v)
            except (TypeError, ValueError):
                return d

        g = self._setting_vars
        n, s, e, cr = self.cfg.network, self.cfg.search, self.cfg.email, self.cfg.crawl
        n.timeout = as_int(g["network.timeout"].get(), n.timeout)
        n.max_retries = as_int(g["network.max_retries"].get(), n.max_retries)
        n.rate_limit_per_domain = as_float(
            g["network.rate_limit_per_domain"].get(), n.rate_limit_per_domain)
        n.global_concurrency = as_int(
            g["network.global_concurrency"].get(), n.global_concurrency)
        n.respect_robots = bool(g["network.respect_robots"].get())
        s.results_per_engine = as_int(
            g["search.results_per_engine"].get(), s.results_per_engine)
        s.max_sites_to_visit = as_int(
            g["search.max_sites_to_visit"].get(), s.max_sites_to_visit)
        s.crawl_depth = as_int(g["search.crawl_depth"].get(), s.crawl_depth)
        s.rank_results = bool(g["search.rank_results"].get())
        cr.company_pages_only = bool(g["crawl.company_pages_only"].get())
        e.validate = bool(g["email.validate"].get())
        e.smtp_check = bool(g["email.smtp_check"].get())
        e.infer_patterns = bool(g["email.infer_patterns"].get())
        try:
            self.cfg.save()
            messagebox.showinfo("ContactHarvester", "Settings saved to config.yaml.")
        except Exception as exc:
            messagebox.showerror("ContactHarvester", f"Could not save settings:\n{exc}")

    def _clear_logs(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    # =================================================================
    def _on_close(self) -> None:
        if self.controller and self.controller.is_running:
            if not messagebox.askyesno(
                    "ContactHarvester", "A harvest is running. Cancel and quit?"):
                return
            self.controller.cancel()
            self.controller.wait(timeout=5)
        if self.controller:
            self.controller.close()
        self.destroy()


class _DoneMarker:
    """Sentinel carrying the finalized contact set through the contact queue."""

    def __init__(self, contacts: list[Contact]) -> None:
        self.contacts = contacts


def run_app(config_path: str | Path | None = None) -> None:
    """Entry point used by ``main.py``."""
    from ..utils.logging_conf import setup_logging

    cfg = load_config(config_path)
    cfg.ensure_dirs()
    setup_logging(level=cfg.logging.level, log_file=cfg.log_path, console=cfg.logging.console)
    app = ContactHarvesterApp(cfg)
    app.mainloop()
