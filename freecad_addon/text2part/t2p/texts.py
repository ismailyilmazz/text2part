MAX_DETAIL = 240
MAX_ISSUES = 50
CHECK_ORDER = ("validity", "body", "holes", "pockets", "corners", "surfaces", "symmetric_difference")
CHECK_STEPS = {
    "specification": "checking the specification",
    "reference": "building the reference part from the specification",
    "validity": "checking that the program made one valid solid",
    "body": "checking the outer size",
    "symmetric_difference": "comparing the part with the reference shape",
    "holes": "checking the holes",
    "pockets": "checking the pockets",
    "corners": "checking the corner radii",
    "surfaces": "checking the surfaces",
    "diagnostics": "checking the individual features",
}
UNVERIFIED_REASONS = {
    "boolean_unreliable": "the geometry comparison could not be completed reliably",
    "internal_inconsistency": "the overall shape matches, but a feature check disagrees, so the result is not trusted",
    "reference_unavailable": "the reference part could not be built from the specification",
    "empty_shape": "the program produced an empty shape",
    "missing_report": "the checker returned no report",
}
OUR_SIDE = {
    "worker_crash": "the build process crashed",
    "worker_error": "the build process failed",
    "export_failed": "the part was built but could not be saved as STEP",
}
SERVER_ERRORS = {
    "unknown_request": "The server no longer remembers this request (it may have restarted). Send it again.",
    "request_conflict": "This request was already used with different content. This is a bug in text2part.",
    "bad_request": "The server refused the request: {message} This is a bug in text2part.",
    "internal_error": "The server failed while handling the request. Send it again.",
    "quota_exceeded": "The model quota is used up. {wait}",
    "model_timeout": "The model did not answer in time. Send the request again.",
    "model_unavailable": "The model is busy right now. Send the request again in a little while.",
    "model_unreachable": "The server could not reach the model. Send the request again.",
    "model_auth": "The server's model key was rejected. The server needs fixing.",
    "model_not_found": "The server is set up with a model name that does not exist. The server needs fixing.",
    "model_config": "The server's model is not set up. The server needs fixing.",
}
RETRY = ("internal_error", "model_timeout", "model_unavailable", "model_unreachable", "quota_exceeded")


def wait_text(seconds: object) -> str:
    if isinstance(seconds, int) and not isinstance(seconds, bool) and seconds > 0:
        return f"Try again in {seconds} seconds."
    return "Try again later."


def server_error(code: object, message: object, retry_after: object = None) -> str:
    template = SERVER_ERRORS.get(code) if isinstance(code, str) else None
    message = first_line(message)
    if template is None:
        detail = message or (code if isinstance(code, str) else "")
        return (
            f"The server reported a problem: {detail}"
            if detail
            else "The server reported a problem it did not describe."
        )
    return template.format(message=message, wait=wait_text(retry_after))


def first_line(text: object) -> str:
    if not isinstance(text, str) or not text.strip():
        return ""
    line = text.strip().splitlines()[0]
    return line if len(line) <= MAX_DETAIL else line[: MAX_DETAIL - 3] + "..."


def checks_of(result: dict) -> list:
    report = result.get("report")
    checks = report.get("checks") if isinstance(report, dict) else None
    return [check for check in checks if isinstance(check, dict)] if isinstance(checks, list) else []


def name_of(check: dict) -> str:
    name = check.get("name")
    return name if isinstance(name, str) else ""


def first_failure(checks: list) -> dict | None:
    failed = {name_of(check): check for check in reversed(checks) if check.get("status") == "FAIL"}
    return next((failed[name] for name in CHECK_ORDER if name in failed), None)


def problem_of(check: dict) -> str:
    problems = check.get("problems")
    if isinstance(problems, list) and problems:
        return first_line(problems[0])
    return first_line(check.get("message"))


def unverified_lines(result: dict) -> list:
    code = result.get("code")
    known = code if isinstance(code, str) else ""
    checks = checks_of(result)
    if code == "internal_inconsistency":
        check = first_failure(checks)
    else:
        check = next((item for item in checks if item.get("status") == "UNVERIFIED"), None)
    reason = UNVERIFIED_REASONS.get(known)
    lines = [
        "The part could not be verified, so it is shown as an unverified draft.",
        f"Reason: {reason or f'the check ended with {code!r}'}.",
    ]
    if check is None:
        lines.append("It stopped while reading the checker's report.")
        return lines
    lines.append(f"It stopped while {CHECK_STEPS.get(name_of(check), 'checking the part')}.")
    detail = problem_of(check)
    if detail:
        lines.append(f"Details: {detail}")
    return lines


def failed_lines(result: dict) -> list:
    code = result.get("code")
    code = code if isinstance(code, str) else ""
    if code in OUR_SIDE:
        return ["The part could not be finished because of a problem on our side.", f"Reason: {OUR_SIDE[code]}."]
    if code == "resource_limit":
        return ["The part could not be finished within the memory and time limits of the build. Try a simpler part."]
    if not isinstance(result.get("report"), dict):
        return ["The model could not write a working program for this part. Try describing it differently."]
    lines = ["The part does not match the specification, so it is shown as a failed draft."]
    check = first_failure(checks_of(result))
    detail = problem_of(check) if check else ""
    if detail:
        lines.append(f"Main difference: {detail}")
    return lines


def issue_lines(result: dict) -> list:
    issues = result.get("issues")
    if not isinstance(issues, list):
        return []
    return [f"- {first_line(issue)}" for issue in issues[:MAX_ISSUES] if first_line(issue)]


THREAD_NOTE = "Tapped holes are drilled at tap-drill size; the thread itself is not modelled."


def thread_note(spec: object) -> str:
    holes = spec.get("holes") if isinstance(spec, dict) else None
    tapped = isinstance(holes, list) and any(isinstance(hole, dict) and hole.get("thread") for hole in holes)
    return THREAD_NOTE if tapped else ""


def attempt_summary(result: dict) -> str:
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or len(attempts) <= 1:
        return ""
    return f"It took {len(attempts)} attempts."
