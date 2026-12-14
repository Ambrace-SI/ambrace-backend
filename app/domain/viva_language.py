"""The languages a viva can be held in (AMBRACE-122).

The codes are the ones the mobile app's language menu sends. Whatever the code,
the examiner understands all three and speaks no other language.
"""

from typing import Literal

VivaLanguage = Literal["en", "hi", "hinglish"]

# Sessions saved before AMBRACE-122 were all English.
DEFAULT_VIVA_LANGUAGE: VivaLanguage = "en"
