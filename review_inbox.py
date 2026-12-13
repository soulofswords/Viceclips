"""Local review inbox and a non-activating desktop notification."""
import ctypes.wintypes
import json
import os
from pathlib import Path
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import queue as messages
from PIL import Image, ImageTk

from direct_youtube import DirectQueue
from youtube_queue import digest, write_json

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"


def pending(q):
    return [(p, j) for p, j in q.items() if j["status"] == "review"]


def notify(q, state, launch):
    marker = state / "review-alerts.json"
    seen = set(json.loads(marker.read_bytes())) if marker.exists() else set()
    active = {j["sha"] for _, j in pending(q)}
    if active - seen:
        launch(len(active - seen))
    if active != seen:
        write_json(marker, sorted(active))


def reject(q, path, sha):
    with q.lock:
        job = json.loads(path.read_bytes())
        if job["sha"] != sha or job["status"] != "review":
            raise ValueError("This clip is no longer awaiting review.")
        job["status"] = "rejected"
        write_json(path, job)


def show_inbox(root):
    root.title("ViceClips Review")
    root.geometry(f"850x580+{max(0,(root.winfo_screenwidth()-850)//2)}+{max(0,(root.winfo_screenheight()-580)//2)}")
    root.minsize(780, 540)
    root.configure(bg="#f3f5fa")
    ttk.Label(root, text="ViceClips   /   Review inbox", font=("Segoe UI", 18, "bold")).pack(anchor="w", padx=20, pady=16)
    body = ttk.Frame(root, padding=14)
    body.pack(fill="both", expand=True)
    left = ttk.Frame(body)
    left.pack(side="left", fill="both", expand=True)
    listing = tk.Listbox(left, font=("Segoe UI", 11), width=45, height=9, exportselection=False,
                         selectbackground="#3054bc", activestyle="none")
    listing.pack(fill="both", expand=True)
    info = tk.StringVar()
    ttk.Label(left, textvariable=info, wraplength=455).pack(anchor="w", pady=8)
    ttk.Label(left, text="YouTube title").pack(anchor="w")
    title = ttk.Entry(left, font=("Segoe UI", 11))
    title.pack(fill="x", pady=5)
    right = ttk.Frame(body, padding=(16,0))
    right.pack(side="right", fill="y")
    preview = ttk.Label(right)
    preview.pack()
    status = tk.StringVar(value="Watch the clip and check permission to reuse it before approving.")
    ttk.Label(root, textvariable=status, wraplength=800).pack(pady=10)
    buttons = ttk.Frame(left)
    buttons.pack(fill="x", pady=8)
    q = DirectQueue(STATE)
    rows = []
    watched = set()
    results = messages.Queue()
    busy = False

    def current():
        index = listing.curselection()
        return rows[index[0]] if index else (None, None)

    def select(event=None):
        path, j = current()
        title.delete(0, "end")
        preview.configure(image="")
        info.set("")
        approve.configure(state="disabled")
        if not j:
            return
        title.insert(0, j["title"])
        meta = j.get("origin", {})
        info.set("  •  ".join(str(x) for x in [meta.get("game"), meta.get("channel"), meta.get("title"),
                  j.get("analyzer"), Path(j["video"]).name] if x))
        cover = Path(j["video"]).with_suffix(".jpg")
        if cover.exists():
            with Image.open(cover) as im:
                im.thumbnail((234,416))
                preview.image = ImageTk.PhotoImage(im)
                preview.configure(image=preview.image)
        if j["sha"] in watched and not busy:
            approve.configure(state="normal")

    def refresh():
        if busy:
            return
        rows[:] = sorted(pending(q), key=lambda pair: pair[0].stat().st_mtime, reverse=True)
        listing.delete(0, "end")
        for _, j in rows:
            listing.insert("end", "  " + j.get("origin", {}).get("game", "Local") + "   |   " + j["title"])
        if rows:
            listing.selection_set(0)
        root.title(f"ViceClips Review  ({len(rows)} waiting)")
        select()

    def play():
        _, j = current()
        if j and not busy:
            file = Path(j["video"])
            if file.suffix.lower() != ".mp4" or not file.is_file() or digest(file) != j["sha"]:
                return messagebox.showerror("Unavailable", "The preview is missing or has changed.")
            os.startfile(file)
            watched.add(j["sha"])
            approve.configure(state="normal")

    def skip():
        path, j = current()
        if j and not busy and messagebox.askyesno("Reject clip", "Remove this clip from review without uploading?"):
            reject(q, path, j["sha"])
            refresh()

    def publish():
        nonlocal busy
        _, j = current()
        name = title.get().strip()
        if busy or not j or j["sha"] not in watched:
            return
        if not name or len(name)>100 or any(c in name for c in "<>"):
            return messagebox.showerror("Title", "Enter 1–100 characters without angle brackets.")
        if not messagebox.askyesno("Publish publicly?", f"Upload this clip PUBLICLY to @ViceClips-b1h?\n\n{name}\n\n{j['video']}", default="no"):
            return
        busy = True
        approve.configure(state="disabled")
        status.set("Verifying ViceClips and submitting this one clip…")
        def worker():
            try:
                q.approve(Path(j["video"]), "public", name, expected_sha=j["sha"])
                q.flush()
                result = json.loads((q.root / (j["sha"]+".json")).read_bytes())
                results.put("Upload status: " + result["status"] + "   " + result.get("receipt",""))
            except Exception as exc:
                results.put("Check upload status before retrying. " + (str(exc) if type(exc) is ValueError else type(exc).__name__))
        threading.Thread(target=worker, daemon=False).start()

    def tick():
        nonlocal busy
        if not results.empty():
            status.set(results.get())
            busy = False
            refresh()
        if not busy and {p for p,_ in pending(q)} != {p for p,_ in rows}:
            old = current()[0]
            edited = title.get()
            refresh()
            for i,(p,_) in enumerate(rows):
                if p == old:
                    listing.selection_clear(0,"end")
                    listing.selection_set(i)
                    select()
                    title.delete(0,"end")
                    title.insert(0,edited)
        root.after(4000, tick)

    for label, action in [("Play clip",play), ("Reject",skip), ("Refresh",refresh)]:
        ttk.Button(buttons, text=label, command=action).pack(side="left",padx=3)
    approve = ttk.Button(buttons, text="Approve & publish…", command=publish)
    approve.pack(side="right")
    listing.bind("<<ListboxSelect>>",select)
    listing.bind("<Double-Button-1>",lambda _:play())
    refresh()
    tick()


def main():
    root = tk.Tk()
    if "--notify" in sys.argv:
        import ctypes
        import winsound
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#152544")
        rect = ctypes.wintypes.RECT()
        ctypes.windll.user32.SystemParametersInfoW(48,0,ctypes.byref(rect),0)
        root.geometry(f"366x132+{rect.right-385}+{rect.bottom-150}")
        tk.Label(root, text="ViceClips   •   New clips ready", fg="white", bg="#152544",
                 font=("Segoe UI",13,"bold")).pack(anchor="w",padx=15,pady=(12,4))
        tk.Label(root,text="These clips are waiting for manual review.",bg="#152544",fg="#d6e2ff").pack(anchor="w",padx=15)
        def open_inbox():
            root.after_cancel(timer)
            for widget in root.winfo_children():
                widget.destroy()
            root.overrideredirect(False)
            root.attributes("-topmost",False)
            show_inbox(root)
        ttk.Button(root,text="Review clips",command=open_inbox).pack(side="left",padx=15)
        ttk.Button(root,text="Later",command=root.destroy).pack(side="right",padx=15)
        timer = root.after(25000,root.destroy)
        winsound.MessageBeep()
    else:
        show_inbox(root)
    root.mainloop()


if __name__ == "__main__":
    main()
