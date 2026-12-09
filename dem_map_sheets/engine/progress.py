import sys


class CancelledError(RuntimeError):
    pass


def check_cancel(feedback):
    if feedback is not None and feedback.isCanceled():
        raise CancelledError('処理をキャンセルしました。部分成果は未完了です。')


def report(feedback, message, percent=None):
    check_cancel(feedback)
    if feedback is None:
        print(message, flush=True)
    else:
        feedback.pushInfo(message)
        if percent is not None:
            feedback.setProgress(percent)


def _notify_warning(feedback, message):
    if feedback is None:
        return False
    try:
        feedback.pushWarning(message)
    except Exception:
        # A failed feedback channel should fall back to stderr.
        return False
    return True


def _write_warning(message):
    try:
        print(message, file=sys.stderr)
    except (OSError, ValueError):
        # Console encoding and closed streams can both reject diagnostics.
        return False
    return True


def warn_processing(feedback, message, *, fallback='A DEM Map Sheets warning could not be displayed.'):
    """Report a warning without replacing the active processing exception."""
    if _notify_warning(feedback, message) or _write_warning(message):
        return
    _write_warning(fallback)


def gdal_progress(feedback, start=0, end=25):
    def callback(fraction, message, data):
        if feedback is not None:
            if feedback.isCanceled():
                return 0
            feedback.setProgress(start+(end-start)*fraction)
        return 1
    return callback
