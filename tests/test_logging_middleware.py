"""Tests for LoggingMiddleware action-stream emission level + setup_logging wiring.

The configured ``level`` is the EMISSION level of the action stream, not a
threshold, so a DEBUG-configured stream stays out of INFO-level logs and
surfaces only when DEBUG logging is enabled.
"""

import contextlib
import logging
import subprocess
import sys
from logging.handlers import QueueHandler

import pytest

import cascadeui.utils.logging as log_mod
from cascadeui.setup import setup_middleware
from cascadeui.state.middleware import LoggingMiddleware
from cascadeui.state.singleton import get_store
from cascadeui.utils.logging import setup_logging

_ACTION = {"type": "FOO", "source": "src", "payload": {"a": 1}}


async def _passthrough(action, state):
    return state


@contextlib.contextmanager
def _isolated_root():
    """Yield the ``cascadeui`` logger with a clean handler slate, then stop
    the queue pipeline and restore the original handlers and level."""
    lg = logging.getLogger("cascadeui")
    saved_handlers = lg.handlers[:]
    saved_level = lg.level
    lg.handlers.clear()
    try:
        yield lg
    finally:
        log_mod._teardown_handlers(lg)
        lg.handlers[:] = saved_handlers
        lg.setLevel(saved_level)


class TestActionEmissionLevel:
    """Each action record is emitted at the configured level."""

    async def test_default_emits_at_info(self, caplog):
        mw = LoggingMiddleware()
        with caplog.at_level(logging.DEBUG, logger="cascadeui.actions"):
            await mw(_ACTION, {}, _passthrough)
        recs = [r for r in caplog.records if r.name == "cascadeui.actions"]
        assert len(recs) == 1
        assert recs[0].levelno == logging.INFO

    async def test_debug_emits_at_debug(self, caplog):
        mw = LoggingMiddleware(level="DEBUG")
        with caplog.at_level(logging.DEBUG, logger="cascadeui.actions"):
            await mw(_ACTION, {}, _passthrough)
        recs = [r for r in caplog.records if r.name == "cascadeui.actions"]
        assert len(recs) == 1
        assert recs[0].levelno == logging.DEBUG

    async def test_warning_emits_at_warning(self, caplog):
        mw = LoggingMiddleware(level="WARNING")
        with caplog.at_level(logging.DEBUG, logger="cascadeui.actions"):
            await mw(_ACTION, {}, _passthrough)
        recs = [r for r in caplog.records if r.name == "cascadeui.actions"]
        assert len(recs) == 1
        assert recs[0].levelno == logging.WARNING

    async def test_debug_stream_hidden_under_info(self, caplog):
        """The point of the fix: a DEBUG-configured action stream is filtered
        when the logger's effective level is INFO -- previously impossible
        because emission was hardcoded to INFO."""
        mw = LoggingMiddleware(level="DEBUG")
        with caplog.at_level(logging.INFO, logger="cascadeui.actions"):
            await mw(_ACTION, {}, _passthrough)
        recs = [r for r in caplog.records if r.name == "cascadeui.actions"]
        assert recs == []

    async def test_construction_does_not_pin_logger_threshold(self):
        """Construction must not call setLevel on the shared cascadeui.actions
        logger -- visibility is the handlers' job, per the library convention."""
        logger = logging.getLogger("cascadeui.actions")
        logger.setLevel(logging.NOTSET)
        LoggingMiddleware(level="WARNING")
        assert logger.level == logging.NOTSET

    async def test_passes_action_through_to_next(self):
        mw = LoggingMiddleware()
        seen = {}

        async def _capture(action, state):
            seen["action"] = action
            return "result"

        result = await mw(_ACTION, {"s": 1}, _capture)
        assert result == "result"
        assert seen["action"] is _ACTION

    async def test_a_dict_payload_is_logged_by_its_keys(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="cascadeui.actions"):
            await LoggingMiddleware()(_ACTION, {}, _passthrough)
        assert "payload_keys=['a']" in caplog.records[-1].getMessage()

    @pytest.mark.parametrize("payload", [5, 0, [], "secret"])
    async def test_a_payload_that_is_not_a_dict_is_logged_by_its_type(self, caplog, payload):
        """It raised AttributeError from inside the chain, which stopped the
        dispatch."""
        action = {"type": "FOO", "source": "src", "payload": payload}
        with caplog.at_level(logging.DEBUG, logger="cascadeui.actions"):
            result = await LoggingMiddleware()(action, {"s": 1}, _passthrough)

        assert result == {"s": 1}
        message = caplog.records[-1].getMessage()
        assert f"payload={type(payload).__name__}" in message
        assert "secret" not in message


class TestSetupLoggingActionLevel:
    """setup_logging's ``actions`` knob passes the emission level through."""

    def _installed(self):
        return [m for m in get_store()._middleware if isinstance(m, LoggingMiddleware)]

    def _cleanup(self, saved_level):
        store = get_store()
        store._middleware[:] = [
            m for m in store._middleware if not isinstance(m, LoggingMiddleware)
        ]
        logging.getLogger("cascadeui").setLevel(saved_level)

    def test_actions_true_installs_at_info(self):
        saved = logging.getLogger("cascadeui").level
        self._cleanup(saved)
        try:
            setup_logging(file=False, stream=False, actions=True)
            installed = self._installed()
            assert len(installed) == 1
            assert installed[0]._level == logging.INFO
        finally:
            self._cleanup(saved)

    def test_actions_level_string_passes_through(self):
        saved = logging.getLogger("cascadeui").level
        self._cleanup(saved)
        try:
            setup_logging(file=False, stream=False, actions="DEBUG")
            installed = self._installed()
            assert len(installed) == 1
            assert installed[0]._level == logging.DEBUG
        finally:
            self._cleanup(saved)

    def test_actions_false_skips_install(self):
        saved = logging.getLogger("cascadeui").level
        self._cleanup(saved)
        try:
            setup_logging(file=False, stream=False, actions=False)
            assert self._installed() == []
        finally:
            self._cleanup(saved)

    def test_a_later_call_changes_or_removes_the_action_log_an_earlier_one_installed(self):
        """A second call kept the first call's action log, at its level, even with actions=False."""
        saved = logging.getLogger("cascadeui").level
        self._cleanup(saved)
        try:
            setup_logging(file=False, stream=False)
            setup_logging(file=False, stream=False, actions="DEBUG")
            assert [m._level for m in self._installed()] == [logging.DEBUG]
            setup_logging(file=False, stream=False, actions=False)
            assert self._installed() == []
        finally:
            self._cleanup(saved)

    async def test_an_action_log_the_bot_installed_is_left_alone(self):
        saved = logging.getLogger("cascadeui").level
        self._cleanup(saved)
        try:
            setup_logging(file=False, stream=False)
            bots = LoggingMiddleware(level="WARNING")
            await setup_middleware(bots)
            assert self._installed() == [bots]
            setup_logging(file=False, stream=False, actions="DEBUG")
            assert self._installed() == [bots]
            setup_logging(file=False, stream=False, actions=False)
            assert self._installed() == [bots]
        finally:
            self._cleanup(saved)

    def test_removing_the_action_log_leaves_a_middleware_that_calls_everything_equal(self):
        """The store found the middleware to remove with ``==``, which asks each one's ``__eq__``."""

        class Permissive:
            async def __call__(self, action, state, next_fn):
                return await next_fn(action, state)

            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        saved = logging.getLogger("cascadeui").level
        self._cleanup(saved)
        store = get_store()
        permissive = Permissive()
        store._add_middleware(permissive)
        try:
            setup_logging(file=False, stream=False)
            setup_logging(file=False, stream=False, actions=False)
            assert any(m is permissive for m in store._middleware)
            assert self._installed() == []
        finally:
            store._remove_middleware(permissive)
            self._cleanup(saved)


class TestSetupLoggingColor:
    """setup_logging emits plain console output when color is unsupported."""

    def _stream_fmt(self, **kwargs):
        with _isolated_root() as lg:
            setup_logging(file=False, actions=False, **kwargs)
            # The StreamHandler runs on the listener thread; reach it through
            # the QueueHandler's listener reference.
            qh = next(h for h in lg.handlers if isinstance(h, QueueHandler))
            sh = next(h for h in qh.listener.handlers if isinstance(h, logging.StreamHandler))
            return sh.formatter._formatters[logging.INFO]._fmt

    def test_color_false_emits_plain(self):
        assert "\x1b[" not in self._stream_fmt(color=False)

    def test_color_true_emits_ansi(self):
        assert "\x1b[" in self._stream_fmt(color=True)

    def test_auto_detect_follows_stream_capability(self, monkeypatch):
        # color=None delegates to the detector; a non-color stream -> plain.
        import cascadeui.utils.logging as log_mod

        monkeypatch.setattr(log_mod, "_stream_supports_color", lambda stream: False)
        assert "\x1b[" not in self._stream_fmt()

    def test_no_color_env_forces_plain(self, monkeypatch):
        from cascadeui.utils.logging import _stream_supports_color

        monkeypatch.setenv("NO_COLOR", "1")

        class _TTY:
            def isatty(self):
                return True

        assert _stream_supports_color(_TTY()) is False


class TestSetupLoggingAsyncPipeline:
    """setup_logging routes all library logging through a queue + listener thread."""

    def test_queue_handler_attached_and_listener_running(self):
        with _isolated_root() as lg:
            setup_logging(file=False, actions=False)
            queue_handlers = [h for h in lg.handlers if isinstance(h, QueueHandler)]
            assert len(queue_handlers) == 1
            listener = queue_handlers[0].listener
            assert listener is log_mod._queue_listener
            assert listener._thread is not None and listener._thread.is_alive()
            # No sink handler sits on the logger itself -- the I/O handlers
            # belong to the listener thread.
            assert not any(isinstance(h, logging.StreamHandler) for h in lg.handlers)

    def test_record_lands_in_file(self, tmp_path):
        with _isolated_root():
            setup_logging(stream=False, actions=False, path=str(tmp_path))
            logging.getLogger("cascadeui.state.store").info("queued record %d", 7)
            log_mod._queue_listener.queue.join()
            content = next(tmp_path.glob("cascadeui-*.log")).read_text(encoding="utf-8")
            assert "queued record 7" in content
            assert "cascadeui.state.store" in content
            assert "INFO" in content

    def test_stream_output_arrives(self, capsys):
        with _isolated_root():
            setup_logging(file=False, actions=False, color=False)
            logging.getLogger("cascadeui.test").warning("console line")
            log_mod._queue_listener.queue.join()
            assert "console line" in capsys.readouterr().out

    def test_action_stream_rides_the_queue(self, tmp_path):
        # cascadeui.actions is a child of cascadeui, so LoggingMiddleware
        # output propagates into the same queue with no extra wiring.
        with _isolated_root():
            setup_logging(stream=False, actions=False, path=str(tmp_path))
            logging.getLogger("cascadeui.actions").info("ACTION_DISPATCHED")
            log_mod._queue_listener.queue.join()
            content = next(tmp_path.glob("cascadeui-*.log")).read_text(encoding="utf-8")
            assert "ACTION_DISPATCHED" in content

    def test_exception_text_survives_the_queue(self, tmp_path):
        with _isolated_root():
            setup_logging(stream=False, actions=False, path=str(tmp_path))
            try:
                raise ValueError("boom")
            except ValueError:
                logging.getLogger("cascadeui.views.base").error("failed", exc_info=True)
            log_mod._queue_listener.queue.join()
            content = next(tmp_path.glob("cascadeui-*.log")).read_text(encoding="utf-8")
            assert "Traceback" in content
            assert "ValueError: boom" in content

    def test_shutdown_flushes_queued_records(self, tmp_path):
        with _isolated_root():
            setup_logging(stream=False, actions=False, path=str(tmp_path))
            logger = logging.getLogger("cascadeui.flush")
            for i in range(200):
                logger.info("flush record %d", i)
            log_mod._stop_queue_listener()
            content = next(tmp_path.glob("cascadeui-*.log")).read_text(encoding="utf-8")
            assert content.count("flush record") == 200

    def test_atexit_flushes_on_interpreter_exit(self, tmp_path):
        # A subprocess that exits without stopping the listener must still
        # land every record: the atexit hook drains the queue, then
        # logging.shutdown flushes and closes the sink handlers.
        script = (
            "import logging, sys\n"
            "from cascadeui.utils.logging import setup_logging\n"
            "setup_logging(stream=False, actions=False, path=sys.argv[1])\n"
            "logger = logging.getLogger('cascadeui.exit')\n"
            "for i in range(100):\n"
            "    logger.info('exit record %d', i)\n"
        )
        subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=True, timeout=120)
        content = next(tmp_path.glob("cascadeui-*.log")).read_text(encoding="utf-8")
        assert content.count("exit record") == 100

    def test_repeat_setup_does_not_duplicate(self):
        with _isolated_root() as lg:
            setup_logging(file=False, actions=False)
            first_listener = log_mod._queue_listener
            setup_logging(file=False, actions=False)
            queue_handlers = [h for h in lg.handlers if isinstance(h, QueueHandler)]
            assert len(queue_handlers) == 1
            assert len(lg.handlers) == 1
            # The first listener is stopped and replaced, not stacked.
            assert first_listener._thread is None
            assert log_mod._queue_listener is not first_listener
            assert log_mod._queue_listener._thread.is_alive()

    def test_no_sinks_no_queue(self):
        with _isolated_root() as lg:
            setup_logging(file=False, stream=False, actions=False)
            assert lg.handlers == []
            assert log_mod._queue_listener is None

    def test_handler_param_attaches_directly(self):
        with _isolated_root() as lg:
            own = logging.Handler()
            setup_logging(handler=own, actions=False)
            assert own in lg.handlers
            assert not any(isinstance(h, QueueHandler) for h in lg.handlers)
            # A repeat call detaches the previously supplied handler.
            second = logging.Handler()
            setup_logging(handler=second, actions=False)
            assert own not in lg.handlers
            assert lg.handlers == [second]

    def test_reconfigure_from_queue_to_handler(self):
        with _isolated_root() as lg:
            setup_logging(file=False, actions=False)
            own = logging.Handler()
            setup_logging(handler=own, actions=False)
            assert not any(isinstance(h, QueueHandler) for h in lg.handlers)
            assert own in lg.handlers
            assert log_mod._queue_listener is None


class TestErrorsWithNoLoggingSetUp:
    """``bot.run()`` sets up logging for ``discord`` alone, so a crash in a bot's
    callback was written nowhere while the person read "Something went wrong"."""

    @contextlib.contextmanager
    def _as_at_import(self):
        """The messages discord.py's log gets, with no handler on the library's
        logger or the root one.

        Entered in the test body, once pytest has put its own handlers on the
        root logger for the test.
        """
        messages = []
        theirs = logging.Handler()
        theirs.emit = lambda record: messages.append(record.getMessage())
        discord_logger = logging.getLogger("discord")
        root = logging.getLogger()
        saved = discord_logger.handlers, discord_logger.propagate, discord_logger.level
        saved_root = root.handlers[:]
        discord_logger.handlers, discord_logger.propagate = [theirs], False
        root.handlers[:] = []
        with _isolated_root():
            log_mod._log_unheard_errors()
            try:
                yield messages
            finally:
                root.handlers[:] = saved_root
                discord_logger.handlers, discord_logger.propagate = saved[:2]
                discord_logger.setLevel(saved[2])

    def test_an_error_reaches_discord_pys_log_and_the_rest_stays_silent(self):
        logger = logging.getLogger("cascadeui.views.base")
        with self._as_at_import() as heard:
            logger.warning("slow")
            logger.error("crashed")
        assert heard == ["crashed"]

    @pytest.mark.parametrize("where", ["cascadeui", "cascadeui.views", "root"])
    def test_a_log_that_hears_the_library_is_the_only_one_written(self, where):
        own = []
        mine = logging.Handler()
        mine.emit = lambda record: own.append(record.getMessage())
        listening = logging.getLogger(None if where == "root" else where)
        with self._as_at_import() as heard:
            listening.addHandler(mine)
            try:
                logging.getLogger("cascadeui.views.base").error("crashed")
            finally:
                listening.removeHandler(mine)
        assert (own, heard) == (["crashed"], [])

    def test_a_silenced_discord_py_log_stays_silent(self):
        with self._as_at_import() as heard:
            logging.getLogger("discord").setLevel(logging.CRITICAL)
            logging.getLogger("cascadeui").error("crashed")
        assert heard == []

    def test_a_discord_py_handler_set_above_errors_stays_silent(self):
        with self._as_at_import() as heard:
            logging.getLogger("discord").handlers[0].setLevel(logging.CRITICAL)
            logging.getLogger("cascadeui").error("crashed")
        assert heard == []

    @pytest.mark.parametrize("where", ["cascadeui", "cascadeui.views"])
    def test_a_library_log_set_not_to_propagate_stays_silent(self, where):
        """Turning propagation off is a common way to silence a library."""
        stopped = logging.getLogger(where)
        with self._as_at_import() as heard:
            stopped.propagate = False
            try:
                logging.getLogger("cascadeui.views.base").error("crashed")
            finally:
                stopped.propagate = True
        assert heard == []

    def test_an_error_tracker_hooking_call_handlers_sees_an_error_once(self, monkeypatch):
        """Sentry hooks ``Logger.callHandlers``; going through discord's logger made two reports."""
        seen = []
        original = logging.Logger.callHandlers

        def hooked(self, record):
            seen.append(self.name)
            return original(self, record)

        monkeypatch.setattr(logging.Logger, "callHandlers", hooked)
        with self._as_at_import() as heard:
            logging.getLogger("cascadeui.views.base").error("crashed")
        assert (heard, seen) == (["crashed"], ["cascadeui.views.base"])

    def test_a_filter_raising_on_discord_pys_log_stays_out_of_the_library(self, monkeypatch):
        failed = []
        monkeypatch.setattr(log_mod._UnheardErrors, "handleError", lambda self, r: failed.append(r))

        class Refusing(logging.Filter):
            def filter(self, record):
                raise RuntimeError("filter broke")

        refusing = Refusing()
        with self._as_at_import():
            logging.getLogger("discord").addFilter(refusing)
            try:
                logging.getLogger("cascadeui.views.base").error("crashed")
            finally:
                logging.getLogger("discord").removeFilter(refusing)
        assert [record.getMessage() for record in failed] == ["crashed"]

    def test_a_bot_that_reloads_the_package_reads_each_error_once(self):
        with self._as_at_import() as heard:
            log_mod._log_unheard_errors()
            logging.getLogger("cascadeui").error("crashed")
        assert heard == ["crashed"]

    def test_importing_the_package_is_enough(self):
        code = (
            "import logging, discord, cascadeui\n"
            "discord.utils.setup_logging(root=False)\n"
            "logging.getLogger('cascadeui.views.base').error('crashed')\n"
        )
        ran = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
        )
        assert ran.stderr.count("crashed") == 1, ran.stderr


class TestLogFiles:
    """The file sink writes one file per day and deletes only files it wrote."""

    def _touch(self, folder, *names):
        for name in names:
            (folder / name).write_text("", encoding="utf-8")

    @pytest.mark.parametrize(
        "prefix, own, others",
        [
            ("cascadeui", "cascadeui-{}.log", ["cascadeui_errors.log", "discord.log"]),
            ("", "{}.log", ["discord.log", "other-tool.log", "2026-10-01-backup.log"]),
        ],
    )
    def test_the_purge_deletes_only_its_own_files_oldest_first(self, tmp_path, prefix, own, others):
        days = ["2026-10-01", "2026-10-02", "2026-10-03"]
        self._touch(tmp_path, *[own.format(day) for day in days], *others)
        log_mod._purge_old_log_files(str(tmp_path), prefix, 2)
        left = {p.name for p in tmp_path.iterdir()}
        assert left == {own.format("2026-10-02"), own.format("2026-10-03"), *others}

    def test_the_purge_orders_by_the_date_in_the_name(self, tmp_path, monkeypatch):
        days = ("2026-10-01", "2026-10-02", "2026-10-03")
        for day in days:
            self._touch(tmp_path, f"cascadeui-{day}.log")
        # File times run backwards against the dates, so a purge ordering by any
        # of them keeps the oldest file. Set here, not by writing the files in
        # reverse: two writes can land in one tick of the file system's clock.
        backwards = {f"cascadeui-{day}.log": -i for i, day in enumerate(days)}
        for name in ("getctime", "getmtime", "getatime"):
            monkeypatch.setattr(
                log_mod.os.path, name, lambda path: backwards.get(log_mod.os.path.basename(path), 0)
            )
        log_mod._purge_old_log_files(str(tmp_path), "cascadeui", 1)
        assert {p.name for p in tmp_path.iterdir()} == {"cascadeui-2026-10-03.log"}

    def test_a_record_after_midnight_goes_to_the_new_days_file(self, tmp_path, monkeypatch):
        handler = log_mod._DailyFileHandler(str(tmp_path), "cascadeui", 1, "a", "utf-8")
        try:
            today = log_mod.datetime.now().date()
            handler.emit(logging.makeLogRecord({"msg": "before", "levelno": 20}))
            real = log_mod.datetime

            class Tomorrow(real):
                @classmethod
                def now(cls, tz=None):
                    return real.now(tz) + log_mod.timedelta(days=1)

            monkeypatch.setattr(log_mod, "datetime", Tomorrow)
            after = logging.makeLogRecord({"msg": "after", "levelno": 20})
            after.created = handler._rollover_at
            handler.emit(after)
        finally:
            handler.close()
        tomorrow = today + log_mod.timedelta(days=1)
        assert (tmp_path / f"cascadeui-{tomorrow}.log").read_text(encoding="utf-8") == "after\n"
        # max_files=1: the switch deleted the previous day's file.
        assert not (tmp_path / f"cascadeui-{today}.log").exists()


class TestLevelNames:
    """A misspelled level raises instead of falling back to INFO."""

    def test_setup_logging_refuses_an_unknown_level(self):
        with _isolated_root() as lg:
            setup_logging(level="DEBUG", file=False, stream=False, actions=False)
            with pytest.raises(ValueError, match="'DEBG' is not a logging level"):
                setup_logging(level="DEBG", file=False, stream=False, actions=False)
            assert lg.level == logging.DEBUG

    def test_setup_logging_refuses_an_unknown_action_level(self):
        with _isolated_root():
            with pytest.raises(ValueError, match="actions level 'VERBOSE'"):
                setup_logging(actions="VERBOSE", file=False, stream=False)

    def test_logging_middleware_refuses_an_unknown_level(self):
        with pytest.raises(ValueError, match="LoggingMiddleware level 'DEBG'"):
            LoggingMiddleware(level="DEBG")

    @pytest.mark.parametrize("name, value", [("warn", logging.WARNING), ("debug", logging.DEBUG)])
    def test_known_names_still_work(self, name, value):
        assert LoggingMiddleware(level=name)._level == value

    def test_a_numeric_level_passes_through(self):
        with _isolated_root() as lg:
            setup_logging(level=15, file=False, stream=False, actions=False)
            assert lg.level == 15


class TestPresetNames:
    """A misspelled colour or template preset raises, as a misspelled level does.

    Both fell back to the default with nothing said, and on a console that shows
    no colour the colours were never even looked up.
    """

    @pytest.mark.parametrize("color", [True, False], ids=["color", "plain"])
    def test_an_unknown_colour_preset_raises_and_keeps_the_previous_setup(self, color):
        with _isolated_root() as lg:
            setup_logging(level="DEBUG", file=False, actions=False)
            before = lg.handlers[:]
            with pytest.raises(ValueError, match="colors 'oceann' is not a preset") as raised:
                setup_logging(colors="oceann", color=color, file=False, actions=False)
            assert "'ocean'" in str(raised.value) and "ColorScheme" in str(raised.value)
            assert lg.handlers == before and lg.level == logging.DEBUG

    def test_an_unknown_template_preset_raises_with_no_console(self):
        """The file sink reads the template too, so the check is not the console's."""
        with _isolated_root():
            with pytest.raises(ValueError, match="template 'minimall' is not a preset"):
                setup_logging(template="minimall", stream=False, file=False, actions=False)

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"colors": 5}, "colors must be a ColorScheme or a preset name, got int"),
            (
                {"template": ["minimal"]},
                "template must be a FormatTemplate or a preset name, got list",
            ),
        ],
        ids=["colors-int", "template-list"],
    )
    def test_a_preset_of_the_wrong_type_raises(self, kwargs, message):
        with _isolated_root():
            with pytest.raises(TypeError, match=message):
                setup_logging(file=False, actions=False, **kwargs)

    @pytest.mark.parametrize("value", ["10", None, 2.5, True], ids=["str", "none", "float", "bool"])
    def test_a_max_files_that_is_not_an_int_raises_and_keeps_the_previous_setup(
        self, value, tmp_path
    ):
        """It raised Python's own TypeError once the earlier sinks were gone, leaving no logging."""
        with _isolated_root() as lg:
            setup_logging(level="DEBUG", file=False, actions=False)
            before = lg.handlers[:]
            with pytest.raises(TypeError, match=r"max_files must be a whole number of files"):
                setup_logging(path=str(tmp_path), max_files=value, actions=False)
            assert lg.handlers == before and lg.level == logging.DEBUG

    @pytest.mark.parametrize("name", sorted(log_mod.COLOR_SCHEMES))
    def test_every_colour_preset_still_works(self, name):
        with _isolated_root():
            setup_logging(colors=name, color=True, file=False, actions=False)

    @pytest.mark.parametrize("name", sorted(log_mod.FORMAT_TEMPLATES))
    def test_every_template_preset_still_works(self, name):
        with _isolated_root():
            setup_logging(template=name, file=False, actions=False)

    def test_the_formatters_refuse_an_unknown_name_too(self):
        with pytest.raises(ValueError, match=r"ColoredStreamFormatter\(\) colors 'oceann'"):
            log_mod.ColoredStreamFormatter(colors="oceann")
        with pytest.raises(ValueError, match=r"FileFormatter\(\) template 'minimall'"):
            log_mod.FileFormatter(template="minimall")
