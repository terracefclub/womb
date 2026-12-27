"""Synthetic visitors for the demonstration: PEOPLE threads read public pages of every service for SECONDS while
one signed-in person keeps Windmill's worker busy with a script that holds a large table.

    load.py CA_FILE SECONDS PEOPLE WINDMILL_SESSION_FILE

Prints one JSON object: requests, failures by service, the 95th percentile of the response time, and finished jobs.
"""
import http.client
import json
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

PAGES = {
    "website": ["https://web.terrace.invalid/", "https://web.terrace.invalid/events/"],
    "cms": ["https://cms.terrace.invalid/admin/login"],
    "identity": ["https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration", "https://identity.terrace.invalid/realms/terrace/account/"],
    "documents": ["https://documents.terrace.invalid/signin"],
    "windmill": ["https://windmill.terrace.invalid/api/version", "https://windmill.terrace.invalid/user/login"],
    "vault": ["https://vault.terrace.invalid/", "https://vault.terrace.invalid/api/config"],
}


def visit(context, stop, seconds, failures, lock):
    pages = [(service, url) for service, urls in PAGES.items() for url in urls]
    while time.monotonic() < stop:
        for service, url in pages:
            started = time.monotonic()
            problem = None
            try:
                with urllib.request.urlopen(url, timeout=30, context=context) as response:
                    response.read()
            except urllib.error.HTTPError as error:
                problem = str(error.code)
            except (OSError, http.client.HTTPException) as error:
                problem = type(error).__name__
            with lock:
                seconds.append(time.monotonic() - started)
                if problem:
                    failures[f"{service} {problem}"] = failures.get(f"{service} {problem}", 0) + 1
            time.sleep(0.2)


def work(context, stop, session, finished):
    """Two jobs at a time: one runs, one waits. The browser checks' own jobs queue behind them."""
    [token] = [cookie["value"] for cookie in json.load(open(session))["cookies"] if cookie["name"] == "token"]

    def call(route, data=None):
        request = urllib.request.Request("https://windmill.terrace.invalid/api/w/terrace/" + route, data=data, headers={"Cookie": "token=" + token, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30, context=context) as response:
            return response.read().decode()

    waiting = []
    while time.monotonic() < stop or waiting:
        try:
            if time.monotonic() < stop and len(waiting) < 2:
                waiting.append(call("jobs/run/p/f/sso-rehearsal/heavy", b"{}").strip('"'))
            finished["succeeded" if json.loads(call("jobs_u/completed/get/" + waiting[0]))["success"] else "failed"] += 1
            waiting.pop(0)
        except urllib.error.HTTPError as error:
            if error.code != 404:  # still queued or running
                finished["refused"] += 1
        except OSError:
            finished["refused"] += 1
        if time.monotonic() > stop + 120:
            finished["unfinished"] = len(waiting)
            return
        time.sleep(1)


def main(ca, duration, people, session):
    context = ssl.create_default_context(cafile=ca)
    stop, seconds, failures, lock = time.monotonic() + int(duration), [], {}, threading.Lock()
    threads = [threading.Thread(target=visit, args=(context, stop, seconds, failures, lock)) for _ in range(int(people))]
    jobs = {"succeeded": 0, "failed": 0, "refused": 0, "unfinished": 0}
    threads.append(threading.Thread(target=work, args=(context, stop, session, jobs)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    seconds.sort()
    print(json.dumps({"people": int(people), "requests": len(seconds), "failures": failures, "p95Seconds": round(seconds[int(len(seconds) * 0.95)], 2), "jobs": jobs}))


if __name__ == "__main__":
    main(*sys.argv[1:])
