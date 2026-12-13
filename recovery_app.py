import json
import os
import queue
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:
    class _TkFallback:
        Tk = object
    tk = _TkFallback()
    filedialog = messagebox = ttk = None

SECTOR_SIZE = 512
SCAN_CHUNK = 4 * 1024 * 1024
MAX_CARVE = 256 * 1024 * 1024


@dataclass
class Device:
    path: str
    name: str
    size: int
    kind: str = ""

    def label(self):
        return f"{self.name} — {self.size / (1024 ** 3):.2f} GB — {self.path}"


@dataclass
class FileSignature:
    name: str
    ext: str
    start: bytes
    end: bytes | None
    max_size: int


@dataclass
class Candidate:
    number: int
    kind: str
    ext: str
    offset: int
    size: int
    complete: bool
    readable: bool

    @property
    def key(self):
        return f"{self.ext}:{self.offset}"


SIGNATURES = [
    FileSignature("JPEG", ".jpg", b"\xff\xd8\xff", b"\xff\xd9", 64 * 1024 * 1024),
    FileSignature("PNG", ".png", b"\x89PNG\r\n\x1a\n", b"IEND\xaeB`\x82", 128 * 1024 * 1024),
    FileSignature("PDF", ".pdf", b"%PDF-", b"%%EOF", 256 * 1024 * 1024),
    FileSignature("ZIP/Office", ".zip", b"PK\x03\x04", b"PK\x05\x06", 256 * 1024 * 1024),
    FileSignature("MP4/MOV", ".mp4", b"ftyp", None, 512 * 1024 * 1024),
]


def human_size(value):
    number = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return f"{number:.1f} {unit}"
        number /= 1024


def list_devices():
    if os.name != "nt":
        return []
    script = r"""
$ErrorActionPreference='SilentlyContinue'
Get-CimInstance Win32_DiskDrive | ForEach-Object {
  [PSCustomObject]@{DeviceID=$_.DeviceID;Model=$_.Model;Size=[int64]$_.Size;InterfaceType=$_.InterfaceType;MediaType=$_.MediaType}
} | ConvertTo-Json -Compress
"""
    try:
        output = subprocess.check_output(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            text=True,
            timeout=10,
        )
        data = json.loads(output) if output.strip() else []
        if isinstance(data, dict):
            data = [data]
        return [
            Device(
                item.get("DeviceID"),
                item.get("Model") or "Dispositivo físico",
                int(item.get("Size") or 0),
                f"{item.get('InterfaceType') or ''} {item.get('MediaType') or ''}".strip(),
            )
            for item in data
            if item.get("DeviceID") and int(item.get("Size") or 0) > 0
        ]
    except Exception:
        devices = []
        for index in range(16):
            path = rf"\\.\PhysicalDrive{index}"
            try:
                # A enumeração por tamanho no fallback é apenas auxiliar; a leitura
                # do PhysicalDrive propriamente dita nunca usa SEEK_END.
                with open(path, "rb") as handle:
                    handle.seek(0)
                    size = 0
                    while handle.read(SECTOR_SIZE):
                        size += SECTOR_SIZE
                        if size > 2 * 1024 ** 4:
                            break
                devices.append(Device(path, f"PhysicalDrive{index}", size))
            except OSError:
                pass
        return devices


def aligned_read(handle, offset, length):
    """Lê um intervalo usando offset/tamanho múltiplos de setor e remove o prefixo."""
    if offset < 0 or length <= 0:
        return b""
    aligned_offset = (offset // SECTOR_SIZE) * SECTOR_SIZE
    prefix = offset - aligned_offset
    aligned_length = ((prefix + length + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
    handle.seek(aligned_offset)
    raw = handle.read(aligned_length)
    if not raw:
        return b""
    return raw[prefix:prefix + length]


def read_candidate(handle, candidate_offset, signature, total, cancel, emit):
    """Lê um candidato sem gravá-lo; retorna bytes, complete e readable."""
    remaining = min(signature.max_size, max(0, total - candidate_offset))
    result = bytearray()
    position = candidate_offset
    readable = True
    while remaining > 0 and not cancel.is_set():
        take = min(SCAN_CHUNK, remaining)
        try:
            block = aligned_read(handle, position, take)
        except OSError as exc:
            readable = False
            emit("read_error", position, str(exc))
            break
        if not block:
            readable = False
            break
        result.extend(block)
        position += len(block)
        remaining -= len(block)
        if signature.end:
            end_at = result.find(signature.end)
            if end_at >= 0:
                result = result[:end_at + len(signature.end)]
                return bytes(result), True, readable
        if signature.ext == ".mp4" and len(result) >= 8:
            box_size = int.from_bytes(result[0:4], "big")
            if 8 <= box_size <= len(result):
                return bytes(result[:box_size]), True, readable
        emit("candidate_bytes", len(result))
    return bytes(result), False, readable


def scan_device(device, cancel, emit):
    """Varre a origem e somente retorna metadados; nenhuma saída é criada."""
    candidates = []
    seen = set()
    with open(device.path, "rb", buffering=0) as handle:
        total = device.size
        if total <= 0:
            raise OSError("Tamanho do dispositivo físico inválido")
        offset = 0
        carry = b""
        while offset < total and not cancel.is_set():
            try:
                chunk = aligned_read(handle, offset, min(SCAN_CHUNK, total - offset))
            except OSError as exc:
                emit("read_error", offset, str(exc))
                offset += SECTOR_SIZE
                carry = b""
                emit("progress", min(offset / total, 1.0), offset, total)
                continue
            if not chunk:
                emit("read_error", offset, "leitura retornou zero bytes")
                offset += SECTOR_SIZE
                continue
            searchable = carry + chunk
            searchable_base = offset - len(carry)
            for signature in SIGNATURES:
                position = 0
                while True:
                    position = searchable.find(signature.start, position)
                    if position < 0:
                        break
                    absolute = searchable_base + position
                    if absolute < 0:
                        position += 1
                        continue
                    # O marcador ftyp começa quatro bytes depois do início do box.
                    candidate_offset = absolute - 4 if signature.ext == ".mp4" and absolute >= 4 else absolute
                    key = (signature.ext, candidate_offset)
                    if key not in seen:
                        seen.add(key)
                        try:
                            data, complete, readable = read_candidate(
                                handle, candidate_offset, signature, total, cancel, emit
                            )
                            if len(data) >= len(signature.start):
                                candidate = Candidate(
                                    len(candidates) + 1,
                                    signature.name,
                                    signature.ext,
                                    candidate_offset,
                                    len(data),
                                    complete,
                                    readable,
                                )
                                candidates.append(candidate)
                                emit("candidate", candidate)
                        except OSError as exc:
                            emit("read_error", candidate_offset, str(exc))
                    position += 1
            offset += len(chunk)
            carry = searchable[-max(len(item.start) for item in SIGNATURES):]
            emit("progress", min(offset / total, 1.0), offset, total)
    emit("scan_done", candidates)


def unique_path(folder, offset, ext):
    candidate = folder / f"recuperado_{offset:012x}{ext}"
    index = 1
    while candidate.exists():
        candidate = folder / f"recuperado_{offset:012x}_{index}{ext}"
        index += 1
    return candidate


def recover_candidate(device, candidate, output_dir, cancel, emit):
    signature = next(item for item in SIGNATURES if item.ext == candidate.ext)
    output_dir.mkdir(parents=True, exist_ok=True)
    with open(device.path, "rb", buffering=0) as handle:
        data, complete, readable = read_candidate(
            handle, candidate.offset, signature, device.size, cancel, emit
        )
    if cancel.is_set() or not data:
        return None, complete, readable
    destination = unique_path(output_dir, candidate.offset, candidate.ext)
    with open(destination, "wb") as output:
        output.write(data)
    return destination, complete, readable


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Recuperador USB — leitura segura")
        self.geometry("980x680")
        self.minsize(820, 560)
        self.devices = []
        self.candidates = []
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        self._build()
        self.refresh_devices()
        self.after(100, self.process_events)

    def _build(self):
        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)
        ttk.Label(root, text="Recuperação de arquivos apagados", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        ttk.Label(root, text="Fluxo seguro: 1) varrer e listar candidatos; 2) selecionar; 3) recuperar em outro disco.").pack(anchor="w", pady=(2, 12))

        source = ttk.LabelFrame(root, text="1. Unidade física de origem", padding=10)
        source.pack(fill="x", pady=5)
        source_row = ttk.Frame(source); source_row.pack(fill="x")
        self.device_var = tk.StringVar()
        self.device_combo = ttk.Combobox(source_row, textvariable=self.device_var, state="readonly")
        self.device_combo.pack(side="left", fill="x", expand=True)
        ttk.Button(source_row, text="Atualizar", command=self.refresh_devices).pack(side="left", padx=(8, 0))
        ttk.Label(source, text="A unidade de origem é aberta somente para leitura. Execute como administrador.", foreground="#555").pack(anchor="w", pady=(7, 0))

        destination = ttk.LabelFrame(root, text="2. Pasta de destino", padding=10)
        destination.pack(fill="x", pady=5)
        destination_row = ttk.Frame(destination); destination_row.pack(fill="x")
        self.dest_var = tk.StringVar()
        ttk.Entry(destination_row, textvariable=self.dest_var).pack(side="left", fill="x", expand=True)
        ttk.Button(destination_row, text="Escolher…", command=self.choose_dest).pack(side="left", padx=(8, 0))

        actions = ttk.Frame(root); actions.pack(fill="x", pady=7)
        self.scan_btn = ttk.Button(actions, text="1. Varrer e listar arquivos", command=self.start_scan)
        self.scan_btn.pack(side="left")
        self.recover_btn = ttk.Button(actions, text="3. Recuperar selecionados", command=self.start_recovery, state="disabled")
        self.recover_btn.pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="Selecionar todos", command=self.select_all).pack(side="left", padx=(8, 0))
        self.stop_btn = ttk.Button(actions, text="Parar", command=self.stop, state="disabled")
        self.stop_btn.pack(side="right")

        listing = ttk.LabelFrame(root, text="2. Candidatos encontrados — selecione as linhas desejadas", padding=8)
        listing.pack(fill="both", expand=True, pady=5)
        columns = ("number", "type", "offset", "size", "status")
        self.tree = ttk.Treeview(listing, columns=columns, show="headings", selectmode="extended")
        self.tree.heading("number", text="#")
        self.tree.heading("type", text="Tipo")
        self.tree.heading("offset", text="Offset")
        self.tree.heading("size", text="Tamanho")
        self.tree.heading("status", text="Leitura")
        self.tree.column("number", width=45, anchor="e")
        self.tree.column("type", width=150, anchor="w")
        self.tree.column("offset", width=160, anchor="e")
        self.tree.column("size", width=120, anchor="e")
        self.tree.column("status", width=180, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview); scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)

        self.progress = ttk.Progressbar(root, maximum=100); self.progress.pack(fill="x", pady=5)
        self.status_var = tk.StringVar(value="Pronto. Escolha uma unidade e inicie a varredura.")
        ttk.Label(root, textvariable=self.status_var).pack(anchor="w")
        log_frame = ttk.LabelFrame(root, text="Detalhes", padding=6); log_frame.pack(fill="both", expand=False, pady=5)
        self.log = tk.Text(log_frame, height=7, state="disabled", wrap="word"); self.log.pack(fill="both", expand=True)
        ttk.Label(root, text="A varredura não grava arquivos. Arquivos fragmentados, sobrescritos ou com setores ilegíveis podem ser incompletos.", foreground="#8a4b08").pack(anchor="w")

    def append_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def refresh_devices(self):
        self.devices = list_devices()
        self.device_combo["values"] = [device.label() for device in self.devices]
        if self.devices:
            self.device_combo.current(0)
            self.append_log(f"{len(self.devices)} dispositivo(s) físico(s) encontrado(s).")
        elif os.name != "nt":
            self.append_log("Modo de desenvolvimento: os dispositivos aparecem no Windows.")
        else:
            self.append_log("Nenhum dispositivo listado. Tente Atualizar como administrador.")

    def choose_dest(self):
        selected = filedialog.askdirectory(title="Escolha uma pasta fora da unidade de origem")
        if selected:
            self.dest_var.set(selected)

    def selected_device(self):
        index = self.device_combo.current()
        return self.devices[index] if 0 <= index < len(self.devices) else None

    def start_scan(self):
        device = self.selected_device()
        if not device:
            return messagebox.showwarning("Unidade", "Selecione uma unidade física.")
        self.tree.delete(*self.tree.get_children())
        self.candidates = []
        self.cancel.clear()
        self.scan_btn.configure(state="disabled")
        self.recover_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress["value"] = 0
        self.append_log("Iniciando varredura sem gravar arquivos.")
        self.worker = threading.Thread(target=self.scan_worker, args=(device,), daemon=True)
        self.worker.start()

    def scan_worker(self, device):
        try:
            scan_device(device, self.cancel, lambda *event: self.events.put(event))
        except PermissionError:
            self.events.put(("fatal", "Acesso negado. Execute o aplicativo como administrador."))
        except OSError as exc:
            self.events.put(("fatal", f"Falha de acesso ao dispositivo: {exc}"))
        except Exception as exc:
            self.events.put(("fatal", f"Erro inesperado na varredura: {exc}"))
        finally:
            self.events.put(("worker_done",))

    def start_recovery(self):
        device = self.selected_device()
        destination = Path(self.dest_var.get()).expanduser()
        selected_ids = self.tree.selection()
        if not device or not selected_ids:
            return messagebox.showwarning("Seleção", "Selecione pelo menos um candidato.")
        if not destination:
            return messagebox.showwarning("Destino", "Escolha a pasta de destino.")
        if not messagebox.askyesno("Confirmar recuperação", "Os candidatos selecionados serão lidos novamente e salvos no destino. Continuar?"):
            return
        selected = [self.candidates[int(self.tree.item(item, "values")[0]) - 1] for item in selected_ids]
        self.cancel.clear(); self.scan_btn.configure(state="disabled"); self.recover_btn.configure(state="disabled"); self.stop_btn.configure(state="normal")
        self.worker = threading.Thread(target=self.recovery_worker, args=(device, selected, destination), daemon=True)
        self.worker.start()

    def recovery_worker(self, device, selected, destination):
        for index, candidate in enumerate(selected, 1):
            if self.cancel.is_set(): break
            try:
                path, complete, readable = recover_candidate(device, candidate, destination, self.cancel, lambda *event: self.events.put(event))
                self.events.put(("recovered", candidate, path, complete, readable))
            except (OSError, ValueError) as exc:
                self.events.put(("recover_error", candidate, str(exc)))
            self.events.put(("recovery_progress", index, len(selected)))
        self.events.put(("recovery_done",))

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())

    def stop(self):
        self.cancel.set()
        self.status_var.set("Parando após a leitura atual…")

    def process_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "progress":
                    _, ratio, done, total = event
                    self.progress["value"] = ratio * 100
                    self.status_var.set(f"Varredura: {human_size(done)} de {human_size(total)} ({ratio * 100:.1f}%)")
                elif kind == "candidate":
                    candidate = event[1]
                    self.candidates.append(candidate)
                    status = "completo" if candidate.complete else "incompleto"
                    if not candidate.readable: status += ", leitura parcial"
                    self.tree.insert("", "end", values=(candidate.number, candidate.kind, f"{candidate.offset:,}", human_size(candidate.size), status))
                    self.append_log(f"Candidato: {candidate.kind} em {candidate.offset:,} ({human_size(candidate.size)}, {status}).")
                elif kind == "read_error":
                    self.append_log(f"Aviso: setor em {event[1]:,} não pôde ser lido; a varredura continuou. Detalhe: {event[2]}")
                elif kind == "scan_done":
                    self.append_log(f"Varredura concluída: {len(event[1])} candidato(s), nenhum arquivo foi gravado.")
                    self.recover_btn.configure(state="normal" if event[1] else "disabled")
                elif kind == "recovered":
                    candidate, path, complete, readable = event[1:]
                    if path:
                        self.append_log(f"Recuperado: {path} ({'completo' if complete else 'incompleto'}).")
                    else:
                        self.append_log(f"Não foi possível recuperar o candidato em {candidate.offset:,}.")
                elif kind == "recover_error":
                    self.append_log(f"Falha no candidato em {event[1].offset:,}: {event[2]}")
                elif kind == "recovery_progress":
                    self.progress["value"] = event[1] / event[2] * 100
                    self.status_var.set(f"Recuperação: {event[1]} de {event[2]} candidato(s)")
                elif kind == "fatal":
                    self.append_log(event[1]); messagebox.showerror("Falha", event[1])
                elif kind in ("worker_done", "recovery_done"):
                    self.scan_btn.configure(state="normal")
                    self.recover_btn.configure(state="normal" if self.candidates else "disabled")
                    self.stop_btn.configure(state="disabled")
                    if self.cancel.is_set(): self.status_var.set("Operação interrompida.")
                    elif kind == "recovery_done": self.status_var.set("Recuperação concluída. Confira a pasta de destino.")
        except queue.Empty:
            pass
        self.after(100, self.process_events)


if __name__ == "__main__":
    App().mainloop()
