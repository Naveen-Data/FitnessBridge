"""Sends the server's log files to OCI Logging. Oracle's own agent does not support this Arm server.

Off until OCI_LOG_ID is set. The server signs in as itself, so there is no key to keep: its dynamic group needs
"use log-content". A line counts as sent only once Oracle has it, so an outage or a restart loses nothing.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

import server_log

FILES = ("api.log", "sync.log")
PAUSE = 15
MOST = 400_000  # bytes read for one request


def start():
    """Send in the background for as long as this process runs."""
    folder, log_id = os.getenv("LOG_DIR"), os.getenv("OCI_LOG_ID")
    if folder and log_id:
        threading.Thread(target=_run, args=(folder, log_id), daemon=True).start()


def _run(folder, log_id):
    send, trouble = None, None
    while True:
        try:
            send = send or _oracle(log_id)
            while send_new(folder, send):
                pass
            if trouble:
                server_log.note("Logs reach Oracle again")
            trouble = None
        except Exception as exc:
            # Said once per kind of trouble: this line is itself waiting to be sent.
            now = (type(exc).__name__, getattr(exc, "status", None), getattr(exc, "code", None))
            if now != trouble:
                server_log.note("Logs not sent to Oracle; will keep trying", logging.WARNING,
                                status=now[1], code=now[2], error=server_log.fault(exc))
            trouble = now
        time.sleep(PAUSE * (4 if trouble else 1))


def _oracle(log_id):
    import oci  # slow to load, and only needed when this is on

    signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    client = oci.loggingingestion.LoggingClient({}, signer=signer, timeout=(10, 30))
    models = oci.loggingingestion.models

    def send(name, entries):
        client.put_logs(log_id, models.PutLogsDetails(specversion="1.0", log_entry_batches=[models.LogEntryBatch(
            source="fitnessbridge", type="fitnessbridge." + name.removesuffix(".log"), subject=name,
            defaultlogentrytime=entries[-1][1],
            entries=[models.LogEntry(id=ident, time=when, data=line) for ident, when, line in entries],
        )]))

    return send


def send_new(folder, send):
    """Send the next lines of each file and remember how far it got. True while there may be more."""
    marks = os.path.join(folder, "sent.json")
    try:
        with open(marks) as file:
            sent = json.load(file)
    except (OSError, ValueError):
        sent = {}
    more = False
    for name in FILES:
        found = _next(folder, name, sent.get(name))
        if not found:
            continue
        inode, begin, data = found
        entries, at = [], begin
        for raw in data.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                # The same line always has the same ID, should it ever be sent twice.
                entries.append((str(uuid5(NAMESPACE_URL, f"{name}:{inode}:{at}:{line}")), _when(line), line))
            at += len(raw)
        if entries:
            send(name, entries)
        sent[name] = [inode, at]
        with open(marks + ".new", "w") as file:
            json.dump(sent, file)
        os.replace(marks + ".new", marks)
        more = True
    return more


def _next(folder, name, mark):
    """The next whole lines not sent yet, as (file's inode, where they begin, bytes)."""
    path = os.path.join(folder, name)
    files = []
    for file in (f"{path}.3", f"{path}.2", f"{path}.1", path):  # oldest first; a full file moves up one number
        try:
            files.append((file, os.stat(file).st_ino))
        except OSError:
            continue
    if mark:
        known = [index for index, (_, inode) in enumerate(files) if inode == mark[0]]
        files = files[known[0]:] if known else files
    else:
        files = files[-1:]
    for file, inode in files:
        begin = mark[1] if mark and inode == mark[0] else 0
        with open(file, "rb") as reader:
            # It may have moved up since it was listed; the next round finds it again.
            if os.fstat(reader.fileno()).st_ino != inode:
                return None
            if begin > os.fstat(reader.fileno()).st_size:
                begin = 0
            reader.seek(begin)
            data = reader.read(MOST)
        whole = data[:data.rfind(b"\n") + 1]
        if whole:
            return inode, begin, whole
    return None


def _when(line):
    try:
        return datetime.fromisoformat(json.loads(line)["time"])
    except (ValueError, KeyError, TypeError):
        return datetime.now().astimezone()
