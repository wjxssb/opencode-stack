"""Pruned Linux inotify adapter for the installed watchdog API.

Watchdog's recursive Inotify and emitter walkers descend every directory.
Keep its native event decoding and move pairing, but manage recursion here so
ignored dependency trees never allocate watches or generate synthetic events.
"""

import errno
import os

from watchdog.events import (
    DirCreatedEvent, DirDeletedEvent, DirModifiedEvent, DirMovedEvent,
    FileCreatedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent,
)
from watchdog.observers.api import BaseObserver, ObservedWatch
from watchdog.observers.inotify import InotifyEmitter
from watchdog.observers.inotify_buffer import InotifyBuffer
from watchdog.observers.inotify_c import Inotify, InotifyConstants, InotifyEvent, inotify_rm_watch
from watchdog.utils import BaseThread
from watchdog.utils.delayed_queue import DelayedQueue


class PrunedInotify(Inotify):
    def __init__(self, path, *, ignore_directory, event_mask=None):
        self.ignore_directory = ignore_directory
        self._move_watches = {}
        try:
            # Native recursive=False disables both unpruned os.walk paths in
            # watchdog (startup and its nested dynamic-create simulation).
            super().__init__(path, recursive=False, event_mask=event_mask)
            self._is_reading = False
            self._add_tree(path)
        except BaseException:
            # No reader thread exists yet. Inotify.close() assumes a reader
            # when __init__ fails, so explicitly close all acquired fds.
            self._closed = True
            for name in ("_inotify_fd", "_kill_r", "_kill_w"):
                fd = getattr(self, name, None)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            raise

    def _walk(self, path):
        if self.ignore_directory(os.fsdecode(path)):
            return
        for root, directories, files in os.walk(path):
            directories[:] = [name for name in directories
                if not os.path.islink(os.path.join(root, name))
                and not self.ignore_directory(os.fsdecode(os.path.join(root, name)))]
            yield root, directories, files

    def _add_tree(self, path, *, synthetic=False):
        events = []
        for root, _directories, files in self._walk(path):
            if root not in self._wd_for_path:
                try:
                    self._add_watch(root, self._event_mask)
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                        continue  # directory vanished during discovery
                    raise
            if synthetic:
                wd = self._wd_for_path[root]
                events.extend(InotifyEvent(wd, InotifyConstants.IN_CREATE, 0,
                    name, os.path.join(root, name)) for name in files)
        return events

    def remember_move_from_event(self, event):
        super().remember_move_from_event(event)
        if event.is_directory:
            prefix = event.src_path + os.fsencode(os.path.sep)
            self._move_watches[event.cookie] = [
                (path, wd) for path, wd in self._wd_for_path.items()
                if path == event.src_path or path.startswith(prefix)
            ]

    def _remove_snapshot(self, snapshot):
        for path, wd in snapshot:
            # Keep descriptor bookkeeping until IN_IGNORED is decoded by the
            # native reader; deleting it now makes that reader raise KeyError.
            if self._path_for_wd.get(wd) == path:
                inotify_rm_watch(self.fd, wd)

    def remove_moved_out(self, event):
        with self._lock:
            snapshot = self._move_watches.pop(event.cookie, [])
            self._remove_snapshot(snapshot)
            self._moved_from_events.pop(event.cookie, None)

    def read_events(self, **kwargs):
        events = super().read_events(**kwargs)
        with self._lock:
            synthetic = []
            for event in events:
                if event.is_directory and event.is_moved_to:
                    source = self.source_for_move(event)
                    snapshot = self._move_watches.pop(event.cookie, [])
                    renamed = []
                    for old, wd in snapshot:
                        new = event.src_path + old[len(source):] if source else old
                        if self._wd_for_path.get(old) == wd:
                            del self._wd_for_path[old]
                        self._wd_for_path[new] = wd
                        self._path_for_wd[wd] = new
                        renamed.append((new, wd))
                    if self.ignore_directory(os.fsdecode(event.src_path)):
                        self._remove_snapshot(renamed)
                    else:
                        synthetic.extend(self._add_tree(event.src_path, synthetic=True))
                    self._moved_from_events.pop(event.cookie, None)
                elif event.is_directory and event.is_create:
                    if not self.ignore_directory(os.fsdecode(event.src_path)):
                        synthetic.extend(self._add_tree(event.src_path, synthetic=True))
                elif event.is_moved_to:
                    self._moved_from_events.pop(event.cookie, None)
            return events + synthetic


class PrunedBuffer(InotifyBuffer):
    def __init__(self, path, *, ignore_directory, on_error, event_mask=None):
        BaseThread.__init__(self)
        self._queue = DelayedQueue(self.delay)
        self.on_error = on_error
        self._inotify = PrunedInotify(path, ignore_directory=ignore_directory, event_mask=event_mask)
        try:
            self.start()
        except BaseException:
            self._inotify.close()
            self._queue.close()
            raise

    def run(self):
        try:
            super().run()
        except Exception as exc:
            self.on_error(exc)
        finally:
            self._inotify.close()
            self._queue.close()


class PrunedEmitter(InotifyEmitter):
    def __init__(self, *args, ignore_directory, on_error, **kwargs):
        super().__init__(*args, **kwargs)
        self.ignore_directory = ignore_directory
        self.on_error = on_error

    def on_thread_start(self):
        self._inotify = PrunedBuffer(os.fsencode(self.watch.path),
            ignore_directory=self.ignore_directory, on_error=self.on_error,
            event_mask=self.get_event_mask_from_filter())

    def _emit(self, event):
        path = os.fsdecode(event.src_path)
        # A move across the ignore boundary needs its accepted endpoint.
        if isinstance(event, (DirMovedEvent, FileMovedEvent)):
            if self.ignore_directory(os.path.dirname(path)) and self.ignore_directory(
                os.path.dirname(os.fsdecode(event.dest_path))):
                return
        elif event.is_directory:
            if self.ignore_directory(path):
                return
        elif self.ignore_directory(os.path.dirname(path)):
            return
        self.queue_event(event)

    def queue_events(self, timeout, *, full_events=False):
        buffer = self._inotify
        if buffer is None:
            return
        event = buffer.read_event()
        if not self.should_keep_running():
            return
        if event is None:
            self.stop()
            return
        if isinstance(event, tuple):
            source, destination = event
            src, dest = self._decode_path(source.src_path), self._decode_path(destination.src_path)
            cls = DirMovedEvent if source.is_directory else FileMovedEvent
            self._emit(cls(src, dest))
            if source.is_directory:
                # Reconstruct accepted descendant file moves without walking
                # ignored destination subtrees. Directory deletion is handled
                # by the repository reconciliation callback.
                for root, _dirs, files in buffer._inotify._walk(destination.src_path):
                    for name in files:
                        new = os.path.join(root, name)
                        old = source.src_path + new[len(destination.src_path):]
                        self._emit(FileMovedEvent(self._decode_path(old), self._decode_path(new)))
            return
        path = self._decode_path(event.src_path)
        if event.is_delete_self and path == self.watch.path:
            self._emit(DirDeletedEvent(path))
            self.stop()
        elif event.is_moved_from:
            buffer._inotify.remove_moved_out(event)
            self._emit((DirDeletedEvent if event.is_directory else FileDeletedEvent)(path))
        elif event.is_delete:
            self._emit((DirDeletedEvent if event.is_directory else FileDeletedEvent)(path))
        elif event.is_create or event.is_moved_to:
            self._emit((DirCreatedEvent if event.is_directory else FileCreatedEvent)(path))
        elif event.is_modify or event.is_attrib or event.is_close_write:
            self._emit((DirModifiedEvent if event.is_directory else FileModifiedEvent)(path))


class PrunedInotifyObserver(BaseObserver):
    def __init__(self, *, timeout=1.0):
        self._filters = {}
        super().__init__(self._make_emitter, timeout=timeout)

    def _make_emitter(self, event_queue, watch, **kwargs):
        handler = self._filters[watch.path]
        def failed(exc):
            handler._watch_error = str(exc)
        return PrunedEmitter(event_queue, watch,
            ignore_directory=handler._should_ignore_directory, on_error=failed, **kwargs)

    def schedule(self, event_handler, path, *, recursive=False, event_filter=None):
        self._filters[path] = event_handler
        event_handler._watch_error = ""
        try:
            return super().schedule(event_handler, path, recursive=recursive, event_filter=event_filter)
        except BaseException:
            self._filters.pop(path, None)
            watch = ObservedWatch(path, recursive=recursive, event_filter=event_filter)
            with self._lock:
                self._handlers.pop(watch, None)
            raise

    def unschedule(self, watch):
        try:
            return super().unschedule(watch)
        finally:
            self._filters.pop(watch.path, None)
