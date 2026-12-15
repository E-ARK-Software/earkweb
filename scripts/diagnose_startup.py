#!/usr/bin/env python
# coding=UTF-8
"""
Walk the application startup chain and report the first step that fails.

uwsgi reports import failures in a way that buries the actual traceback, so this
performs the same steps in order and prints the real error. Run it from the
application directory with the application's interpreter:

    cd /opt/earkweb && ./venv/bin/python scripts/diagnose_startup.py
"""

import configparser
import os
import socket
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def report(step, ok, detail=""):
    """Print the outcome of one step."""
    print("%-42s %s" % (step, "OK" if ok else "FAILED"))
    if detail:
        for line in str(detail).rstrip().split("\n"):
            print("    " + line)
    return ok


def check_config_file():
    """Parse settings.cfg the way the application does."""
    path = os.path.join(ROOT, "settings", "settings.cfg")
    if not os.path.exists(path):
        return report("settings.cfg present", False, "not found at %s" % path)
    report("settings.cfg present", True, path)

    # Raw first: this parses without resolving %(...)s, so a failure here is a
    # structural problem rather than an interpolation one.
    try:
        raw = configparser.RawConfigParser()
        raw['DEFAULT'] = {}
        raw.read(path)
    except Exception:
        return report("settings.cfg structure", False, traceback.format_exc())
    report("settings.cfg structure", True, "sections: %s" % ", ".join(raw.sections()))

    try:
        parser = configparser.ConfigParser()
        parser['DEFAULT'] = {}
        parser.read(path)
        for section in parser.sections():
            for option in parser.options(section):
                parser.get(section, option)
    except configparser.InterpolationError as err:
        return report("settings.cfg value interpolation", False,
                      "%s\nA literal percent sign in a value has to be written as %%%%." % err)
    except Exception:
        return report("settings.cfg value interpolation", False, traceback.format_exc())
    return report("settings.cfg value interpolation", True)


def check_configuration_module():
    """Import config.configuration, which reads every setting the app needs."""
    try:
        from config import configuration
    except Exception:
        return report("config.configuration imports", False, traceback.format_exc())
    report("config.configuration imports", True)

    interesting = ("django_service_url", "public_base_url", "x_accel_redirect_location",
                   "config_path_storage", "config_max_http_download", "config_max_upload_size",
                   "oai_repository_name", "oai_admin_email")
    for name in interesting:
        print("    %-26s %r" % (name, getattr(configuration, name, "<not defined>")))

    storage = getattr(configuration, "config_path_storage", None)
    if storage:
        report("storage path readable", os.path.isdir(storage), storage)
        if getattr(configuration, "x_accel_redirect_location", ""):
            pairtree = os.path.join(storage, "pairtree_root")
            report("pairtree_root under storage path", os.path.isdir(pairtree), pairtree)
    return True


def check_django():
    """Set Django up and load the WSGI application, exactly as uwsgi does."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "earkweb.settings")
    try:
        import django
        django.setup()
    except Exception:
        return report("django.setup()", False, traceback.format_exc())
    report("django.setup()", True)

    try:
        from django.urls import get_resolver
        get_resolver().url_patterns
    except Exception:
        return report("URL configuration loads", False, traceback.format_exc())
    report("URL configuration loads", True)

    try:
        from earkweb.wsgi import application  # noqa: F401
    except Exception:
        return report("earkweb.wsgi:application loads", False, traceback.format_exc())
    return report("earkweb.wsgi:application loads", True)


def check_runtime():
    """Check the things uwsgi needs from the host, which are not Python problems."""
    ini = os.path.join(ROOT, "earkweb.ini")
    if not os.path.exists(ini):
        report("earkweb.ini present", False, ini)
        return
    # uwsgi ini files repeat keys such as 'env' and use their own %VAR% placeholder
    # syntax, so they need a non-strict parser with interpolation switched off.
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read(ini)
    except Exception:
        report("earkweb.ini readable", False, traceback.format_exc())
        return
    settings = dict(parser.items("uwsgi")) if parser.has_section("uwsgi") else {}

    pidfile = settings.get("pidfile")
    if pidfile:
        directory = os.path.dirname(pidfile)
        # /var/run is a tmpfs on most systems and is emptied on reboot, which
        # makes uwsgi fail before it logs anything useful.
        report("pidfile directory exists", os.path.isdir(directory),
               "%s (create it, or let a tmpfiles.d rule recreate it on boot)" % directory)

    chdir = settings.get("chdir")
    if chdir:
        report("uwsgi chdir exists", os.path.isdir(chdir), chdir)

    http_socket = settings.get("http-socket", "")
    if ":" in http_socket:
        host, _, port = http_socket.rpartition(":")
        host = host or "0.0.0.0"
        probe = socket.socket()
        probe.settimeout(2)
        in_use = probe.connect_ex(("127.0.0.1" if host == "0.0.0.0" else host, int(port))) == 0
        probe.close()
        report("listening port free", not in_use,
               "%s is already in use - an earlier uwsgi may still be running" % http_socket
               if in_use else http_socket)

    for key in ("req-logger", "logger"):
        value = settings.get(key, "")
        if value.startswith("file:"):
            directory = os.path.dirname(value[len("file:"):])
            report("log directory writable (%s)" % key,
                   os.path.isdir(directory) and os.access(directory, os.W_OK), directory)


def main():
    print("earkweb startup diagnosis")
    print("root: %s" % ROOT)
    print("python: %s" % sys.executable)
    print("-" * 64)
    if not check_config_file():
        print("\nStopped: the configuration file could not be read.")
        return 1
    print("-" * 64)
    if not check_configuration_module():
        print("\nStopped: settings could not be loaded.")
        return 1
    print("-" * 64)
    if not check_django():
        print("\nStopped: the application could not be loaded. "
              "The traceback above is what uwsgi is failing on.")
        return 1
    print("-" * 64)
    check_runtime()
    print("-" * 64)
    print("The application itself loads. If uwsgi still will not start, the cause "
          "is in the host checks above or in /var/log/earkweb/earkweb.err.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
