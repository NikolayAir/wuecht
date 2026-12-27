import re

from django import template
from django.utils.html import format_html_join
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def duration(milliseconds: int) -> str:
    if milliseconds < 1000:
        return f"{milliseconds} ms"
    seconds, remainder = divmod(milliseconds, 1000)
    if not remainder:
        return f"{seconds} s"
    fraction = f"{remainder:03d}".rstrip("0")
    return f"{seconds}.{fraction} s"


@register.filter
def break_url(value: str) -> str:
    # Keep the scheme together. Break opportunities add no text to the URL.
    parts = re.split(r"(?<=[\w/][./?&=_-])(?=\w)", value)
    return format_html_join(mark_safe("<wbr>"), "{}", ((part,) for part in parts))
