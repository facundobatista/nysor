# Copyright 2025-2026 Facundo Batista
# Licensed under the Apache v2 License
# For further info, check https://github.com/facundobatista/nysor

"""Interface with the Neovim subprocess."""

import asyncio
import logging
import os
import subprocess
import time

import msgpack

from nysor import logtools  # noqa: F401  (patches getLogger, needed for `prefix` below)
from nysor import nvim_versions

# do not poll more frequently than these seconds
POLL_FREEZE_PERIOD = 0.005

# some Neovim translation constants; this is filled by the API info
_EXT_TYPE_CODES = {}

logger = logging.getLogger(__name__, prefix="nvim")


class NeovimError(Exception):
    """Exception that indicates an error from Neovim."""
    def __init__(self, message=None):
        if message is None:
            message = self.__doc__
        super().__init__(message)


class NeovimExecutableNotFound(NeovimError):
    """The executable to run neovim was not found."""


def ext_hook(code, data):
    """Process other external types in msg-unpacking."""
    # code is the type of object
    obj_type = _EXT_TYPE_CODES[code]

    # the payload is the msgpack-encoded integer handle (e.g. b'\xcd\x03\xe8' is 1000, not a raw
    # big-endian int); it must match the plain window id Neovim sends elsewhere
    obj_id = msgpack.unpackb(data)

    return [obj_type, obj_id]


class NvimInterface:
    """Interface with a Neovim process through RPC on its standard pipes (embed mode)."""

    def __init__(self, nvim_exec_path, loop, notification_handler, quit_callback):
        self._loop = loop
        self._notif_handler = notification_handler
        self._raw_nvim_version = None  # will be filled below in the setup

        # the event is to wait for process finalization when we receive the order to close it; at
        # all times the callback is called, as the finalization may be initiated by Neovim itself
        self._quit_processed = asyncio.Event()
        self._quit_callback = quit_callback
        self._neovim_already_finished = False
        self._neovim_being_quited = False

        logger.info("Starting Neovim process in embed mode")
        # the caller (see main.py) always resolves this to a concrete path -- kept here (rather
        # than resolved again) so we always know, and can later report, the actual binary in use
        self.nvim_exec_path = nvim_exec_path
        try:
            self._proc = subprocess.Popen(
                [nvim_exec_path, "--headless", "--embed"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                bufsize=0,
            )
        except FileNotFoundError as exc:
            logger.error("File not found when trying to run nvim: {!r}", exc)
            raise NeovimExecutableNotFound()

        # the msgpack-rpc channel lives on the subprocess' stdio; both ends are non-blocking so
        # reads and writes go through the event loop and never freeze the GUI (a write short on
        # pipe capacity waits for writability, see _send_payload)
        self._stdin = self._proc.stdin
        self._stdout = self._proc.stdout
        os.set_blocking(self._stdin.fileno(), False)
        os.set_blocking(self._stdout.fileno(), False)
        self._send_lock = asyncio.Lock()
        self._loop.add_reader(self._stdout, self._receive_responses)
        logger.info("Neovim connection done")

        self._callbacks = {}
        self._cb_counter = 0
        self._ui_attached = False
        self.last_poll_timestamp = 0

        self._msg_unpacker = msgpack.Unpacker(raw=False, ext_hook=ext_hook)

        # execute _get_api_info asynchronously in the future the to finish setup (and fill
        # these structures we define here as a placeholder)
        self.channel_id = None
        self.nvim_version = None
        self.setup_completed_event = asyncio.Event()
        self._loop.create_task(self._get_api_info())

    async def _get_api_info(self):
        """Retrieve the API info from Neovim and fill some internal structures."""
        self.channel_id, api_metadata = await self.call("nvim_get_api_info")

        # 'types': {'Buffer': {'id': 0, 'prefix': 'nvim_buf_'}, 'Window': {'id': 1, ...
        nvim_types = api_metadata["types"]
        for name, info in nvim_types.items():
            _EXT_TYPE_CODES[info["id"]] = name

        self._raw_nvim_version = api_metadata["version"]
        self.nvim_version = "{major}.{minor}.{patch}".format(**self._raw_nvim_version)
        logger.info("Neovim API info: version {}", self.nvim_version)
        self.setup_completed_event.set()

    def validate_working_version(self):
        """Return True if the nvim version is approved."""
        major = self._raw_nvim_version["major"]
        minor = self._raw_nvim_version["minor"]
        if (major, minor) in nvim_versions.APPROVED:
            return True

        patch = self._raw_nvim_version["patch"]
        if (major, minor, patch) in nvim_versions.APPROVED:
            return True

        return False

    async def quit(self):
        """Finish neovim and close the process.

        This is blocking on purpose, it normally should be fast but if it's not, it's a good idea
        to wait for it, maybe show more info at some point.

        Note that there is no real response to the 'quit' command, the process just disappears
        at some point.
        """
        if self._neovim_already_finished:
            return

        holder = [None]  # default, will remain like this if _quit_processed is set after ending OK

        def eback(message):
            """Error with the 'quit' command, pass the message."""
            holder[0] = message
            self._quit_processed.set()

        # before telling Neovim to quit we need to exit insert mode, if there; simplest way is
        # just send ESC
        await self._request(None, None, "nvim_input", "<Esc>")

        # 'silent' is key: if Neovim can't quit (e.g. E37 for unsaved buffers), the displayed
        # error would leave it stuck at the hit-enter prompt, holding the answer to this very
        # request forever; silenced, there is no display (so no prompt) and the error still
        # surfaces through the response, right away. It is 'qall' (quit *all* windows/tabpages)
        # so this really quits the editor; plain 'quit' would only close the current window
        # when several are open.
        self._neovim_being_quited = True
        await self._request(None, eback, "nvim_command", "silent qall")

        await self._quit_processed.wait()
        self._neovim_being_quited = False
        self._quit_processed.clear()  # for a possible next quitting attempt
        return holder[0]

    async def call(self, method, *params):
        """Call a method with the indicated parameters and wait until result is available."""
        call_result = None
        call_error = None
        event = asyncio.Event()

        def cback(result):
            nonlocal call_result

            call_result = result
            event.set()

        def eback(message):
            nonlocal call_error

            call_error = message
            event.set()

        await self._request(cback, eback, method, *params)
        await event.wait()
        if call_error:
            raise NeovimError(call_error)
        return call_result

    def future_request(self, method, *params):
        """Send a request in the future; response/error, if any, will be discarded."""
        self._loop.create_task(self._request(None, None, method, *params))

    async def _request(self, callback, errback, method, *params):
        """Send a 'request' message to run a method with some optional parameters.

        The callback will be executed when the information is available.
        """
        # filter out UI requests if UI still not attached
        if method == "nvim_ui_attach":
            self._ui_attached = True
        if method.startswith("nvim_ui") and not self._ui_attached:
            logger.debug("Ignoring request as UI still not attached; method: {!r}", method)

            # in case a callback is passed, just call it to close up waiters/coroutines; it's an
            # error condition, but the called method is doomed anyway
            if callback is not None:
                callback(None)
            return

        self._cb_counter += 1
        self._callbacks[self._cb_counter] = (callback, errback)

        # type (0 == request), msgid, method, params
        payload = msgpack.packb([0, self._cb_counter, method.encode("ascii"), params])
        logger.trace(
            "Sending request id={:d} method={!r} params={}",
            self._cb_counter, method, params,
        )
        try:
            await self._send_payload(payload)
        except BrokenPipeError:
            if not self._neovim_being_quited and not self._neovim_already_finished:
                raise

    async def _send_payload(self, payload):
        """Write a payload to Neovim's stdin, waiting for pipe capacity if needed.

        The lock keeps whole messages contiguous: without it, two coroutines hitting a
        full pipe could interleave their chunks while waiting for writability.
        """
        fd = self._stdin.fileno()
        view = memoryview(payload)
        async with self._send_lock:
            while view:
                try:
                    written = os.write(fd, view)
                except BlockingIOError:
                    # fd does not accept even a single byte, so let's register a writer there,
                    # and when it's usable again the loop will set the result in 'writable'
                    # and unblock us
                    writable = self._loop.create_future()
                    self._loop.add_writer(fd, writable.set_result, None)
                    try:
                        await writable
                    finally:
                        self._loop.remove_writer(fd)
                else:
                    view = view[written:]

    def _read_messages(self):
        """Get messages from nvim."""
        while True:
            try:
                data = os.read(self._stdout.fileno(), 4096)
            except BlockingIOError:
                data = b""
            if not data:
                break

            self._msg_unpacker.feed(data)
            for msg in self._msg_unpacker:
                yield msg

    def _receive_responses(self):
        """Receive responses from the nvim process; unpack, log, and send payloads to callbacks.

        Here is where we check if the process is still running, as it allows a frequent
        verification.
        """
        now = time.time()
        if (now - self.last_poll_timestamp) < POLL_FREEZE_PERIOD:
            return
        self.last_poll_timestamp = now

        # really read
        return_code = self._proc.poll()
        logger.trace("Reading response; rc {}", return_code)

        for msgtype, *rest in self._read_messages():
            if msgtype == 1:
                # response
                msgid, error, result = rest
                logger.trace(
                    "Receiving response msgid={:d} error={!r} result={!r}",
                    msgid, error, result,
                )
                callback, errback = self._callbacks.pop(msgid)

                if error is not None:
                    logger.error("Error from Neovim: {!r}", error)
                    if errback is not None:
                        errback(error[1])
                if callback is not None:
                    callback(result)

            elif msgtype == 2:
                # notification
                method, params = rest
                logger.trace("Receiving notification method={!r} params={!r}", method, params)
                self._notif_handler(method, params)

            else:
                logger.error("Bad message type from nvim: {!r} (rest={!r})", msgtype, rest)

        if return_code is not None:
            # process finished; do this closing at the end of the reading in any case there is a
            # final response to read
            logger.info("Neovim process finished")
            self._neovim_already_finished = True
            self._loop.remove_reader(self._stdout)
            self._quit_callback()
            self._quit_processed.set()  # 'quit' processed satisfactorily: Neovim ended
