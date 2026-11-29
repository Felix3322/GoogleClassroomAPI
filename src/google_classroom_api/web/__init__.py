"""Reverse-engineered clients for the private web protocols of Google Forms and Classroom.

Which cookies work where (both measured): the Classroom RPCs accept cookies
exported from an everyday Chrome as well as the ones written by
``python -m google_classroom_api.login``; the Forms editor
(:class:`FormsWeb`/:class:`FormEditor`) was refused with the exported ones and
works with the ones from the sign-in helper.
"""

from .backend import WebClassroomBackend
from .classroom import ClassroomWeb, StreamItemRejected
from .forms import FormEditor, FormsWeb
from .session import WebProtocolError, WebSession

__all__ = ["ClassroomWeb", "WebClassroomBackend", "FormEditor", "FormsWeb",
           "StreamItemRejected", "WebProtocolError", "WebSession"]
