#!/usr/bin/env python3
"""
Desktop To-Do List with Reminders — Modern UI
---------------------------------------------

Same features as your app:
- View filter (All / Active / Completed)
- Pre-alert X minutes before due (configurable)
- Optional auto-snooze during pre-alert window
- Overdue status + row highlight
- Status shows count of items due within 30 minutes

UI refresh:
- Light "card" containers with rounded look
- Segmented view control (All / Active / Completed)
- iOS-style toggle for Auto-snooze
- Accent progress summary (Completed / Total)
- Softer typography and spacing

Run:
  python todo_reminders.py
"""

import sqlite3
import threading
import time
from datetime import datetime
from queue import Queue, Empty

import tkinter as tk
from tkinter import ttk, messagebox

# Optional OS notifications
try:
    from plyer import notification as plyer_notification
except Exception:
    plyer_notification = None

DB_FILE = "todo.db"
POLL_SECONDS = 30
DATE_FMT = "%Y-%m-%d %H:%M"

PRIORITY_LABELS = {0: "Low", 1: "Medium", 2: "High"}

# ---- Palette / Theme ---------------------------------------------------------
BG = "#f6f7f8"           # app background
CARD = "#ffffff"         # card surface
BORDER = "#e7eaee"       # subtle card border
ACCENT = "#22c55e"       # green accent
ACCENT_DARK = "#16a34a"
TEXT = "#101418"
MUTED = "#6b7280"
DANGER = "#b00020"


# ----------------------------- Persistence -----------------------------------
class TaskDB:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _ensure_column(self, table: str, column: str, decl: str):
        cols = [r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")]
        if column not in cols:
            with self._conn:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def _init_schema(self):
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    notes TEXT,
                    due_at INTEGER,
                    priority INTEGER DEFAULT 1,
                    completed INTEGER DEFAULT 0,
                    reminded INTEGER DEFAULT 0,
                    snooze_until INTEGER
                )
                """
            )
        self._ensure_column("tasks", "pre_reminded", "INTEGER DEFAULT 0")

    def list_tasks(self, state: str = "all"):
        base = "SELECT * FROM tasks"
        where = []
        if state == "active":
            where.append("completed = 0")
        elif state == "completed":
            where.append("completed = 1")
        sql = base + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY completed ASC, COALESCE(due_at, 253402300799) ASC, priority DESC, id DESC"
        return list(self._conn.execute(sql))

    def get_task(self, task_id: int):
        return self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    def add_task(self, title: str, notes: str, due_at_ts: int | None, priority: int):
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO tasks (title, notes, due_at, priority, completed, reminded, snooze_until, pre_reminded) "
                "VALUES (?,?,?,?,0,0,NULL,0)",
                (title, notes, due_at_ts, priority),
            )
            return cur.lastrowid

    def update_task(self, task_id: int, title: str, notes: str, due_at_ts: int | None, priority: int):
        with self._conn:
            self._conn.execute(
                "UPDATE tasks SET title=?, notes=?, due_at=?, priority=? WHERE id=?",
                (title, notes, due_at_ts, priority, task_id),
            )
            self._conn.execute(
                "UPDATE tasks SET reminded=0, pre_reminded=0, snooze_until=NULL WHERE id=?",
                (task_id,),
            )

    def delete_task(self, task_id: int):
        with self._conn:
            self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    def set_completed(self, task_id: int, completed: bool = True):
        with self._conn:
            self._conn.execute(
                "UPDATE tasks SET completed=?, reminded=CASE WHEN ?=1 THEN reminded ELSE 0 END, "
                "pre_reminded=CASE WHEN ?=1 THEN pre_reminded ELSE 0 END WHERE id=?",
                (1 if completed else 0, 1 if completed else 0, 1 if completed else 0, task_id),
            )

    def set_reminded(self, task_id: int, reminded: bool):
        with self._conn:
            self._conn.execute("UPDATE tasks SET reminded=? WHERE id=?", (1 if reminded else 0, task_id))

    def set_pre_reminded(self, task_id: int, reminded: bool):
        with self._conn:
            self._conn.execute("UPDATE tasks SET pre_reminded=? WHERE id=?", (1 if reminded else 0, task_id))

    def snooze(self, task_id: int, minutes: int = 5):
        wake = int(time.time() + minutes * 60)
        with self._conn:
            self._conn.execute("UPDATE tasks SET snooze_until=?, reminded=0 WHERE id=?", (wake, task_id))

    def clear_snooze(self, task_id: int):
        with self._conn:
            self._conn.execute("UPDATE tasks SET snooze_until=NULL WHERE id=?", (task_id,))

    def due_candidates(self, now_ts: int):
        sql = (
            "SELECT * FROM tasks "
            "WHERE completed=0 AND due_at IS NOT NULL AND due_at <= ? "
            "AND (snooze_until IS NULL OR snooze_until <= ?) AND reminded=0"
        )
        return list(self._conn.execute(sql, (now_ts, now_ts)))

    def soon_candidates(self, now_ts: int, lead_seconds: int):
        if lead_seconds <= 0:
            return []
        end = now_ts + lead_seconds
        sql = (
            "SELECT * FROM tasks "
            "WHERE completed=0 AND due_at IS NOT NULL AND due_at > ? AND due_at <= ? "
            "AND pre_reminded=0"
        )
        return list(self._conn.execute(sql, (now_ts, end)))


# ----------------------------- Background Worker -----------------------------
class ReminderWorker(threading.Thread):
    def __init__(self, db: TaskDB, out_queue: Queue, stop_event: threading.Event,
                 get_lead_minutes, get_snooze_minutes, get_autosnooze):
        super().__init__(daemon=True)
        self.db = db
        self.out_queue = out_queue
        self.stop_event = stop_event
        self.get_lead_minutes = get_lead_minutes
        self.get_snooze_minutes = get_snooze_minutes
        self.get_autosnooze = get_autosnooze

    def run(self):
        while not self.stop_event.is_set():
            now_ts = int(time.time())
            try:
                lead_secs = max(0, int(self.get_lead_minutes()) * 60)
                for row in self.db.soon_candidates(now_ts, lead_secs):
                    self.db.set_pre_reminded(row["id"], True)
                    if self.get_autosnooze():
                        mins = max(1, int(self.get_snooze_minutes()))
                        self.db.snooze(row["id"], mins)
                        self.out_queue.put({"type": "autosnoozed", "task_id": row["id"]})
                    else:
                        self.out_queue.put({"type": "pre_reminder", "task_id": row["id"]})

                for row in self.db.due_candidates(now_ts):
                    self.out_queue.put({"type": "reminder", "task_id": row["id"]})
                    self.db.set_reminded(row["id"], True)

                for _ in range(POLL_SECONDS):
                    if self.stop_event.is_set():
                        break
                    time.sleep(1)
            except Exception as e:
                self.out_queue.put({"type": "error", "error": str(e)})
                time.sleep(POLL_SECONDS)


# ----------------------------- Small UI helpers ------------------------------
class Card(ttk.Frame):
    """A simple card with rounded look via padding + border frame."""
    def __init__(self, master, **kw):
        super().__init__(master, style="Card.TFrame", padding=12, **kw)


class Segmented(ttk.Frame):
    """Three-segment radio as pill buttons using classic tk.Radiobutton (works everywhere)."""
    def __init__(self, master, variable: tk.StringVar, values: list[str], command=None):
        super().__init__(master)
        self.var = variable
        self.values = values
        self.command = command
        self._buttons = []

        for i, v in enumerate(values):
            b = tk.Radiobutton(
                self, text=v, value=v, variable=self.var, command=self._on_change,
                indicatoron=0, relief="flat", bd=0, padx=12, pady=6,
                highlightthickness=0, bg=CARD, activebackground=CARD,
                fg=TEXT, selectcolor=CARD, font=("TkDefaultFont", 10, "bold")
            )
            b.grid(row=0, column=i, sticky="nsew")
            self._buttons.append(b)
            self.columnconfigure(i, weight=1)

        # update colors when value changes
        self.var.trace_add("write", lambda *_: self._refresh())
        self._refresh()

    def _on_change(self):
        if self.command:
            self.command()
        self._refresh()

    def _refresh(self):
        current = self.var.get()
        for b in self._buttons:
            selected = (b.cget("text") == current)
            if selected:
                b.configure(bg=ACCENT, fg="#ffffff", activebackground=ACCENT)
            else:
                b.configure(bg=CARD, fg=TEXT, activebackground="#f0fdf4")


class ToggleSwitch(tk.Canvas):
    """Canvas-based iOS-like toggle bound to a BooleanVar."""
    def __init__(self, master, variable: tk.BooleanVar, command=None):
        super().__init__(master, width=46, height=26, highlightthickness=0, bg=CARD)
        self.var = variable
        self.command = command
        self.bind("<Button-1>", self._flip)
        self.var.trace_add("write", lambda *_: self._draw())
        self._draw()

    def _flip(self, *_):
        self.var.set(not self.var.get())
        if self.command:
            self.command()

    def _draw(self):
        self.delete("all")
        on = bool(self.var.get())
        # Track
        track_color = ACCENT if on else "#d1d5db"
        self.create_rounded_rect(2, 2, 44, 24, 12, fill=track_color, outline=track_color)
        # Knob
        x = 24 if on else 4
        self.create_oval(x, 4, x+18, 22, fill="#ffffff", outline="#ffffff")

    def create_rounded_rect(self, x1, y1, x2, y2, r, **kw):
        points = [
            x1+r, y1, x2-r, y1, x2, y1, x2, y1+r,
            x2, y2-r, x2, y2, x2-r, y2, x1+r, y2,
            x1, y2, x1, y2-r, x1, y1+r, x1, y1
        ]
        return self.create_polygon(points, smooth=True, **kw)


# ----------------------------- Dialogs ---------------------------------------
class TaskDialog(tk.Toplevel):
    def __init__(self, master, title="Add Task", task=None):
        super().__init__(master)
        self.title(title)
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.result = None  # (title, notes, due_ts, priority)

        card = Card(self)
        card.pack(padx=10, pady=10)

        ttk.Label(card, text="Title *").grid(row=0, column=0, sticky="w", pady=(2, 2))
        self.title_var = tk.StringVar(value=task["title"] if task else "")
        ttk.Entry(card, textvariable=self.title_var, width=42).grid(row=0, column=1, padx=(8, 0))

        ttk.Label(card, text="Due (YYYY-MM-DD HH:MM)").grid(row=1, column=0, sticky="w", pady=(8, 2))
        due_str = ""
        if task and task["due_at"]:
            due_str = datetime.fromtimestamp(task["due_at"]).strftime(DATE_FMT)
        self.due_var = tk.StringVar(value=due_str)
        ttk.Entry(card, textvariable=self.due_var, width=42).grid(row=1, column=1, padx=(8, 0))

        ttk.Label(card, text="Priority").grid(row=2, column=0, sticky="w", pady=(8, 2))
        self.priority_cb = ttk.Combobox(card, values=["Low", "Medium", "High"], state="readonly", width=39)
        self.priority_cb.grid(row=2, column=1, padx=(8, 0))
        self.priority_cb.current(int(task["priority"]) if task else 1)

        ttk.Label(card, text="Notes").grid(row=3, column=0, sticky="nw", pady=(8, 2))
        self.notes_txt = tk.Text(card, width=44, height=6, highlightthickness=1, highlightbackground=BORDER, bd=0)
        self.notes_txt.grid(row=3, column=1, padx=(8, 0))
        if task:
            self.notes_txt.insert("1.0", task["notes"] or "")

        btns = ttk.Frame(self)
        btns.pack(pady=(0, 10))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side=tk.RIGHT, padx=6)
        ttk.Button(btns, text="Save", command=self.on_save, style="Accent.TButton").pack(side=tk.RIGHT)

        self.bind("<Return>", lambda e: self.on_save())
        self.bind("<Escape>", lambda e: self.destroy())

        self.update_idletasks()
        w = self.winfo_width()
        h = self.winfo_height()
        x = master.winfo_rootx() + (master.winfo_width() - w) // 2
        y = master.winfo_rooty() + (master.winfo_height() - h) // 2
        self.geometry(f"{w}x{h}+{x}+{y}")

    def on_save(self):
        title = self.title_var.get().strip()
        if not title:
            messagebox.showwarning("Missing Title", "Please enter a task title.")
            return
        due_raw = self.due_var.get().strip()
        if due_raw:
            try:
                due_ts = int(datetime.strptime(due_raw, DATE_FMT).timestamp())
            except ValueError:
                messagebox.showerror("Invalid Date/Time", f"Please use format {DATE_FMT}.")
                return
        else:
            due_ts = None
        priority = self.priority_cb.current()
        notes = self.notes_txt.get("1.0", tk.END).strip()
        self.result = (title, notes, due_ts, priority)
        self.destroy()


# ----------------------------- Popup -----------------------------------------
class ReminderPopup(tk.Toplevel):
    def __init__(self, master, title, task_row, subtitle, snooze_minutes, on_snooze, on_complete, on_dismiss):
        super().__init__(master)
        self.title(title)
        self.configure(bg=BG)
        self.resizable(False, False)
        self.attributes("-topmost", True)

        card = Card(self)
        card.pack(padx=10, pady=10)

        ttk.Label(card, text=f"⏰ {task_row['title']}", font=("TkDefaultFont", 12, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(4, 2)
        )
        ttk.Label(card, text=subtitle, foreground=MUTED).grid(row=1, column=0, columnspan=3, sticky="w")

        if task_row["notes"]:
            box = tk.Text(card, width=44, height=6, highlightthickness=1, highlightbackground=BORDER, bd=0)
            box.grid(row=2, column=0, columnspan=3, pady=8, sticky="ew")
            box.insert("1.0", task_row["notes"])
            box.configure(state="disabled")

        ttk.Button(card, text=f"Snooze {snooze_minutes} min", command=lambda: on_snooze(task_row["id"], snooze_minutes)).grid(row=3, column=0, padx=4, pady=8)
        ttk.Button(card, text="Complete", style="Accent.TButton", command=lambda: on_complete(task_row["id"])).grid(row=3, column=1, padx=4)
        ttk.Button(card, text="Dismiss", command=lambda: on_dismiss(task_row["id"])).grid(row=3, column=2, padx=4)

        self.update_idletasks()
        w, h = self.winfo_width(), self.winfo_height()
        x = master.winfo_rootx() + master.winfo_width() - w - 30
        y = master.winfo_rooty() + 60
        self.geometry(f"{w}x{h}+{x}+{y}")


# ----------------------------- Main App --------------------------------------
class ToDoApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("To-Do + Reminders")
        self.configure(bg=BG)
        self.geometry("880x620")

        # Theme / styles
        self._init_style()

        # State
        self.db = TaskDB(DB_FILE)
        self.event_queue = Queue()
        self.stop_event = threading.Event()

        self.lead_var = tk.IntVar(value=10)      # minutes before due to alert
        self.snooze_var = tk.IntVar(value=5)     # snooze minutes
        self.autosnooze_var = tk.BooleanVar(value=False)

        self._build_ui()

        self.worker = ReminderWorker(
            self.db, self.event_queue, self.stop_event,
            get_lead_minutes=lambda: self.lead_var.get(),
            get_snooze_minutes=lambda: self.snooze_var.get(),
            get_autosnooze=lambda: self.autosnooze_var.get(),
        )
        self.worker.start()

        self._refresh_list()
        self.after(500, self._process_events)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---- Styles --------------------------------------------------------------
    def _init_style(self):
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass

        # Globalish
        s.configure(".", background=BG, foreground=TEXT)
        s.configure("TLabel", background=CARD)
        s.configure("TFrame", background=BG)
        s.configure("Card.TFrame", background=CARD, bordercolor=BORDER, relief="solid", borderwidth=1)
        s.configure("Accent.TButton", background=ACCENT, foreground="#ffffff")
        s.map("Accent.TButton",
              background=[("active", ACCENT_DARK)],
              foreground=[("disabled", "#e5e7eb")])

        # Treeview
        s.configure("Treeview", background=CARD, fieldbackground=CARD, bordercolor=BORDER, borderwidth=1)
        s.configure("Treeview.Heading", background=CARD)
        s.map("Treeview", background=[("selected", "#e6fbe9")])

    # ---- Build UI -----------------------------------------------------------
    def _build_ui(self):
        wrap = ttk.Frame(self, style="TFrame")
        wrap.pack(fill="both", expand=True, padx=16, pady=16)

        # Top row: controls card + summary card
        top = ttk.Frame(wrap, style="TFrame")
        top.pack(fill="x")

        controls = Card(top)
        controls.pack(side="left", fill="x", expand=True, padx=(0, 8))

        summary = Card(top)
        summary.pack(side="left", fill="x", expand=True, padx=(8, 0))

        # Controls content
        ttk.Label(controls, text="Filters & Reminders", font=("TkDefaultFont", 12, "bold")).grid(row=0, column=0, columnspan=6, sticky="w", pady=(2, 8))

        ttk.Label(controls, text="View").grid(row=1, column=0, sticky="w")
        self.filter_var = tk.StringVar(value="All")
        seg = Segmented(controls, self.filter_var, ["All", "Active", "Completed"], command=self._refresh_list)
        seg.grid(row=1, column=1, sticky="w", padx=8)

        ttk.Label(controls, text="Pre-alert").grid(row=2, column=0, sticky="w", pady=(8, 0))
        tk.Spinbox(controls, from_=0, to=240, width=4, textvariable=self.lead_var,
                   highlightthickness=1, highlightbackground=BORDER, bd=0).grid(row=2, column=1, sticky="w", padx=8, pady=(8, 0))
        ttk.Label(controls, text="min before due", foreground=MUTED).grid(row=2, column=2, sticky="w", pady=(8, 0))

        ttk.Label(controls, text="Snooze").grid(row=3, column=0, sticky="w", pady=(8, 0))
        tk.Spinbox(controls, from_=1, to=240, width=4, textvariable=self.snooze_var,
                   highlightthickness=1, highlightbackground=BORDER, bd=0).grid(row=3, column=1, sticky="w", padx=8, pady=(8, 0))
        ttk.Label(controls, text="minutes", foreground=MUTED).grid(row=3, column=2, sticky="w", pady=(8, 0))

        ttk.Label(controls, text="Auto-snooze pre-alert").grid(row=4, column=0, sticky="w", pady=(10, 0))
        ToggleSwitch(controls, self.autosnooze_var).grid(row=4, column=1, sticky="w", padx=8, pady=(8, 2))

        # Action row
        btns = ttk.Frame(controls, style="Card.TFrame")
        btns.grid(row=5, column=0, columnspan=6, sticky="w", pady=(10, 0))
        ttk.Button(btns, text="➕  Add", command=self.on_add).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="✏️  Edit", command=self.on_edit).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="✅  Complete", command=self.on_complete).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="🗑  Delete", command=self.on_delete).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="😴  Snooze", command=self.on_snooze_button).pack(side=tk.LEFT, padx=2)

        # Summary card
        ttk.Label(summary, text="Summary", font=("TkDefaultFont", 12, "bold")).pack(anchor="w", pady=(2, 6))
        self.summary_label = ttk.Label(summary, text="", foreground=MUTED)
        self.summary_label.pack(anchor="w")

        self.progress_var = tk.DoubleVar(value=0)
        self.progress = ttk.Progressbar(summary, variable=self.progress_var, maximum=100, length=260, mode="determinate")
        self.progress.pack(anchor="w", pady=10)
        self.progress_text = ttk.Label(summary, text="")
        self.progress_text.pack(anchor="w")

        # Tasks card + tree
        list_card = Card(wrap)
        list_card.pack(fill="both", expand=True, pady=16)
        ttk.Label(list_card, text="Tasks", font=("TkDefaultFont", 12, "bold")).pack(anchor="w", pady=(0, 8))

        cols = ("Title", "Due", "Priority", "Status")
        self.tree = ttk.Treeview(list_card, columns=cols, show="headings", selectmode="browse", height=14)
        for col, width in zip(cols, (420, 180, 90, 110)):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=width, anchor=tk.W)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.on_edit())
        self.tree.bind("<Delete>", lambda e: self.on_delete())
        self.tree.bind("<Return>", lambda e: self.on_edit())
        self.tree.tag_configure("completed", foreground="#2e7d32")
        self.tree.tag_configure("overdue", foreground=DANGER)

        # Footer status
        footer = ttk.Frame(wrap, style="TFrame")
        footer.pack(fill="x", pady=(8, 0))
        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(footer, textvariable=self.status_var, foreground=MUTED).pack(anchor="w")

    # ---- Helpers -------------------------------------------------------------
    def _refresh_list(self):
        for iid in self.tree.get_children():
            self.tree.delete(iid)

        state_map = {"All": "all", "Active": "active", "Completed": "completed"}
        state = state_map.get(self.filter_var.get(), "all")

        now_ts = int(time.time())
        total = 0
        done = 0

        for row in self.db.list_tasks(state=state):
            total += 1
            if row["completed"]:
                done += 1

            due_txt = "—"
            if row["due_at"]:
                due_dt = datetime.fromtimestamp(row["due_at"])
                due_txt = due_dt.strftime(DATE_FMT)
            pr = PRIORITY_LABELS.get(int(row["priority"]), "?")

            if row["completed"]:
                st = "Done"
            else:
                st = "Overdue" if (row["due_at"] and row["due_at"] < now_ts) else "Pending"

            iid = str(row["id"])
            self.tree.insert("", tk.END, iid=iid, values=(row["title"], due_txt, pr, st))

            if row["completed"]:
                self.tree.item(iid, tags=("completed",))
            elif not row["completed"] and row["due_at"] and row["due_at"] < now_ts:
                self.tree.item(iid, tags=("overdue",))

        # Summary / progress
        active_rows = [r for r in self.db.list_tasks(state="active")]
        now_ts = int(time.time())
        horizon = now_ts + 30 * 60
        upcoming = sum(1 for r in active_rows if r["due_at"] and now_ts <= r["due_at"] <= horizon)
        self.status_var.set(f"Upcoming (≤30m): {upcoming} task(s)" if upcoming else "No upcoming due tasks")

        total_all = len(self.db.list_tasks(state="all"))
        done_all = sum(1 for r in self.db.list_tasks(state="completed"))
        pct = (done_all / total_all * 100) if total_all else 0
        self.progress_var.set(pct)
        self.progress_text.config(text=f"{done_all} / {total_all} Completed")

        # Also show list counts in the summary label (muted)
        self.summary_label.config(text=f"Showing: {state.capitalize()} • Items: {total}")

    def _selected_id(self):
        sel = self.tree.selection()
        if not sel:
            return None
        try:
            return int(sel[0])
        except Exception:
            return None

    # ---- Actions -------------------------------------------------------------
    def on_add(self):
        dlg = TaskDialog(self, title="Add Task")
        self.wait_window(dlg)
        if dlg.result:
            title, notes, due_ts, priority = dlg.result
            self.db.add_task(title, notes, due_ts, priority)
            self._refresh_list()

    def on_edit(self):
        task_id = self._selected_id()
        if not task_id:
            messagebox.showinfo("Edit Task", "Select a task to edit.")
            return
        row = self.db.get_task(task_id)
        dlg = TaskDialog(self, title="Edit Task", task=row)
        self.wait_window(dlg)
        if dlg.result:
            title, notes, due_ts, priority = dlg.result
            self.db.update_task(task_id, title, notes, due_ts, priority)
            self._refresh_list()

    def on_delete(self):
        task_id = self._selected_id()
        if not task_id:
            messagebox.showinfo("Delete Task", "Select a task to delete.")
            return
        if messagebox.askyesno("Confirm Delete", "Delete selected task?"):
            self.db.delete_task(task_id)
            self._refresh_list()

    def on_complete(self):
        task_id = self._selected_id()
        if not task_id:
            messagebox.showinfo("Complete Task", "Select a task to mark complete.")
            return
        self.db.set_completed(task_id, True)
        self._refresh_list()

    def on_snooze_button(self):
        task_id = self._selected_id()
        if not task_id:
            messagebox.showinfo("Snooze", "Select a task to snooze.")
            return
        self.db.snooze(task_id, self.snooze_var.get())
        self._refresh_list()

    # ---- Events from worker --------------------------------------------------
    def _process_events(self):
        try:
            while True:
                evt = self.event_queue.get_nowait()
                t = evt.get("type")
                if t == "pre_reminder":
                    self._handle_pre_reminder(evt["task_id"])
                elif t == "autosnoozed":
                    self._refresh_list()
                elif t == "reminder":
                    self._handle_due_reminder(evt["task_id"])
                elif t == "error":
                    self.status_var.set(f"Worker error: {evt['error']}")
        except Empty:
            pass
        finally:
            self.after(500, self._process_events)

    def _handle_pre_reminder(self, task_id: int):
        row = self.db.get_task(task_id)
        if not row or row["completed"]:
            return

        if plyer_notification and row["due_at"]:
            mins_left = max(0, int(round((row["due_at"] - time.time()) / 60)))
            try:
                plyer_notification.notify(
                    title=f"Due soon: {row['title']}",
                    message=f"Due at {datetime.fromtimestamp(row['due_at']).strftime(DATE_FMT)}  (~{mins_left} min)",
                    timeout=8,
                    app_name="To-Do Reminders",
                )
            except Exception:
                pass

        def on_snooze(task_id, minutes):
            self.db.snooze(task_id, minutes)
            self._refresh_list()
            popup.destroy()

        def on_complete(task_id):
            self.db.set_completed(task_id, True)
            self._refresh_list()
            popup.destroy()

        def on_dismiss(task_id):
            self._refresh_list()
            popup.destroy()

        due_text = "Due at " + (datetime.fromtimestamp(row["due_at"]).strftime(DATE_FMT) if row["due_at"] else "—")
        popup = ReminderPopup(self, "Due Soon", row, due_text, self.snooze_var.get(),
                              on_snooze, on_complete, on_dismiss)
        try:
            self.bell()
        except Exception:
            pass

    def _handle_due_reminder(self, task_id: int):
        row = self.db.get_task(task_id)
        if not row or row["completed"]:
            return

        msg = datetime.fromtimestamp(row["due_at"]).strftime(DATE_FMT) if row["due_at"] else "Due now"
        if plyer_notification:
            try:
                plyer_notification.notify(
                    title=f"To-Do: {row['title']}",
                    message=f"Due: {msg}",
                    timeout=10,
                    app_name="To-Do Reminders",
                )
            except Exception:
                pass

        def on_snooze(task_id, minutes):
            self.db.snooze(task_id, minutes)
            self._refresh_list()
            popup.destroy()

        def on_complete(task_id):
            self.db.set_completed(task_id, True)
            self._refresh_list()
            popup.destroy()

        def on_dismiss(task_id):
            self._refresh_list()
            popup.destroy()

        popup = ReminderPopup(self, "Reminder", row, f"Due: {msg}", self.snooze_var.get(),
                              on_snooze, on_complete, on_dismiss)
        try:
            self.bell()
        except Exception:
            pass

    def on_close(self):
        self.stop_event.set()
        self.destroy()


if __name__ == "__main__":
    app = ToDoApp()
    app.mainloop()
