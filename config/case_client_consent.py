"""What a client agrees to before sending documents through an upload link.

The advocate's answer H4 (7 Dec 2026): "One-paragraph consent in Marathi and
English: the documents go to the firm's secure system and are used only for the
client's matter." The paragraphs below are our draft of that. The advocate's own
wording replaces them before a real client gets a link: change the text, raise
``VERSION`` and set ``STATUS`` to ``confirmed``.

A client agrees once per case: a new link to the same client keeps it. A new
version is asked again, once, from clients who agreed to an older one.

The client has no account and never sees the Terms of Use, so the outside AI
service that reads the papers is named here too (the user's decision, 16 Dec
2026: say it once, do not ask again and again).
"""
from __future__ import annotations

VERSION = "draft-2"
STATUS = "draft"                      # draft | confirmed

TEXT: dict[str, str] = {
    "en": ("The documents you send here go to your advocate's secure system. They are used only for your "
           "matter. An outside AI service (Google) helps to read them and may do this outside India. By "
           "continuing, you agree to this."),
    "mr": ("तुम्ही येथे पाठवलेली कागदपत्रे तुमच्या वकिलांच्या सुरक्षित प्रणालीत जमा होतात. त्यांचा वापर फक्त तुमच्या "
           "प्रकरणासाठी केला जातो. ती वाचण्यासाठी बाहेरील AI सेवेची (Google) मदत घेतली जाते आणि हे काम भारताबाहेरही "
           "होऊ शकते. पुढे जाऊन तुम्ही याला संमती देता."),
}
LANGUAGES = tuple(TEXT)
