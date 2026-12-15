"""What a client agrees to before sending documents through an upload link.

The advocate's answer H4 (7 Dec 2026): "One-paragraph consent in Marathi and
English: the documents go to the firm's secure system and are used only for the
client's matter." The paragraphs below are our draft of that. The advocate's own
wording replaces them before a real client gets a link: change the text, raise
``VERSION`` and set ``STATUS`` to ``confirmed``. A new version is asked again
from clients who agreed to an older one.
"""
from __future__ import annotations

VERSION = "draft-1"
STATUS = "draft"                      # draft | confirmed

TEXT: dict[str, str] = {
    "en": ("The documents you send here go to your advocate's secure system. They are used only for your "
           "matter. By continuing, you agree to this."),
    "mr": ("तुम्ही येथे पाठवलेली कागदपत्रे तुमच्या वकिलांच्या सुरक्षित प्रणालीत जमा होतात. त्यांचा वापर फक्त तुमच्या "
           "प्रकरणासाठी केला जातो. पुढे जाऊन तुम्ही याला संमती देता."),
}
LANGUAGES = tuple(TEXT)
