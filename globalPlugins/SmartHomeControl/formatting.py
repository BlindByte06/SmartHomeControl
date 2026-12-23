# -*- coding: utf-8 -*-
"""Smart Home Control - numbers the way the interface language writes them.

Sixteen places wrote their decimals with a comma of their own making
(``f"{x:.2f}".replace(".", ",")``), and the rest with Python's point. So an
English interface heard "0,52 kilowatt hours" while a German one heard
"21.5 degrees" - each language got half of its numbers wrong.

The separator is therefore a text of the catalogue like any other: the
translator of a language decides how it writes a number, and every place
that shows one goes through here.

Not for the CSV export: a spreadsheet reads the separator of the Windows
region, not the one of the NVDA language (see history.export_csv).

The readings that carry a unit of their own live here too: the Wi-Fi signal
and the fine dust, so every platform and the F1 help word them alike.
"""

try:
    import addonHandler
    addonHandler.initTranslation()
except Exception:  # outside of NVDA (checks, build)
    pass
if "_" not in globals():
    def _(s):
        return s


def _localise(text):
    """Puts the language's separator into ``text`` written with a point."""
    integer, point, fraction = text.partition(".")
    if not point:
        return text
    # Translators: How a number with decimals is written wherever the add-on
    # shows or says one (device tree, announcements, history). {integer} is
    # the part before the decimal separator, {fraction} the part after it.
    # English writes a point; German translates this as "{integer},{fraction}".
    return _("{integer}.{fraction}").format(integer=integer, fraction=fraction)


def fmt_decimal(value, digits=1):
    """``value`` with exactly ``digits`` decimals, e.g. "21,5" in German.

    Anything that is not a number comes back as text, unchanged - a reading
    that arrives as something unexpected is still worth showing.
    """
    if value is None:
        return ""
    try:
        text = f"{float(value):.{int(digits)}f}"
    except (TypeError, ValueError):
        return str(value)
    return _localise(text)


def fmt_number(value):
    """``value`` with as many decimals as it has: 230 stays 230, 12.5 -> 12,5."""
    if value is None:
        return ""
    try:
        text = f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)
    return _localise(text)


def signal_level_text(key):
    """A signal level key ('weak' ... 'very_good') in the current language."""
    # Translators: Signal strength levels, as in "Wi-Fi signal: good" or
    # "Wi-Fi signal: good (-58 dBm)".
    names = {
        'weak': _("weak"),
        'medium': _("medium"),
        'good': _("good"),
        'very_good': _("very good"),
    }
    return names.get(key, key)


# Lower bounds in dBm, best first. -58 dBm is good, -80 dBm weak: the usual
# rule of thumb for Wi-Fi, where -67 dBm is about the least that keeps a
# connection reliable.
_WIFI_DBM_LEVELS = ((-55, 'very_good'), (-65, 'good'), (-75, 'medium'))


def wifi_dbm_text(dbm):
    """The value of a "Wi-Fi signal:" line measured in dBm: "good (-58 dBm)".

    The word first, so it reads like the Netatmo line, which only has the
    word; the number after it for whoever moves the router.
    """
    try:
        value = int(round(float(dbm)))
    except (TypeError, ValueError):
        return str(dbm)
    level = 'weak'
    for threshold, key in _WIFI_DBM_LEVELS:
        if value >= threshold:
            level = key
            break
    # Translators: Value of the "Wi-Fi signal:" line for a device that reports
    # dBm. {level} = weak, medium, good or very good; {dbm} = negative number.
    return _("{level} ({dbm} dBm)").format(level=signal_level_text(level),
                                           dbm=value)


def pm_text(kind, value, spoken=False):
    """A fine dust reading with its unit: "PM2.5: 12 µg/m³".

    ``kind`` is 'pm25', 'pm1' or 'pm10'. The F1 help finds the line by what
    stands before the value (see pm_prefix), so it never needs a text of its
    own that a translator could word differently.

    ``spoken``: the unit in words, for an announcement. A reader says
    "µg/m³" letter by letter; on a line of the device tree it is fine, and
    short on a braille display.
    """
    if spoken:
        if kind == 'pm25':
            # Translators: Fine dust reading in a spoken announcement.
            # {value} = number. "PM2.5" with the decimal separator of the
            # language (German: "PM2,5").
            text = _("PM2.5: {value} micrograms per cubic meter")
        elif kind == 'pm1':
            # Translators: As above, for particles up to 1 micrometre
            # (German: "PM1,0").
            text = _("PM1.0: {value} micrograms per cubic meter")
        else:
            # Translators: As above, for particles up to 10 micrometres.
            text = _("PM10: {value} micrograms per cubic meter")
        return text.format(value=value)
    if kind == 'pm25':
        # Translators: Fine dust reading of an air purifier. {value} =
        # micrograms per cubic metre. "PM2.5" is written with the decimal
        # separator of the language (German: "PM2,5").
        text = _("PM2.5: {value} µg/m³")
    elif kind == 'pm1':
        # Translators: As above, for particles up to 1 micrometre (German:
        # "PM1,0").
        text = _("PM1.0: {value} µg/m³")
    else:
        # Translators: As above, for particles up to 10 micrometres.
        text = _("PM10: {value} µg/m³")
    return text.format(value=value)


def pm_prefix(kind):
    """The beginning of a fine dust line up to its value, e.g. "PM2.5: "."""
    return pm_text(kind, "\0").partition("\0")[0]
