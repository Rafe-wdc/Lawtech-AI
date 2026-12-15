"""The email that carries an upload link to the client ("Send link").

Our draft, like the consent paragraph (``config/case_client_consent.py``): the
advocate's wording can replace any line here. It names the advocate and nothing
else. Not the client, the case or the other side: an address typed wrongly must
not tell a stranger whose case it is.
"""
from __future__ import annotations

LANGUAGES = ("en", "mr")            # the order in the email; both are always sent

SENDER = {"named": "{name} via Lawttorney", "unnamed": "Lawttorney"}     # the name beside our address
SUBJECT = {"named": "{name} has asked for your documents", "unnamed": "Your advocate has asked for your documents"}

ASKS = {
    "en": {"named": "{name} has asked you to send documents for your matter.",
           "unnamed": "Your advocate has asked you to send documents for your matter."},
    "mr": {"named": "{name} यांनी तुमच्या प्रकरणासाठी तुम्हाला कागदपत्रे पाठवण्यास सांगितले आहे.",
           "unnamed": "तुमच्या वकिलांनी तुमच्या प्रकरणासाठी तुम्हाला कागदपत्रे पाठवण्यास सांगितले आहे."},
}
BUTTON = {"en": "Send documents", "mr": "कागदपत्रे पाठवा"}
REPLY = {
    "en": {"to_advocate": "For any question, reply to this email. Your reply goes to your advocate.",
           "nobody": "For any question, contact your advocate. Replies to this email are not read."},
    "mr": {"to_advocate": "काही प्रश्न असल्यास या ईमेलला उत्तर द्या. तुमचे उत्तर तुमच्या वकिलांना मिळेल.",
           "nobody": "काही प्रश्न असल्यास तुमच्या वकिलांशी संपर्क साधा. या ईमेलला दिलेली उत्तरे वाचली जात नाहीत."},
}
NOTES = {
    "en": ("You do not need an account or a password. The link works for {days} days.",
           "Please do not forward this email. Anyone who has the link can send documents in your name.",
           "{reply}",
           "If you do not know this advocate, please ignore this email."),
    "mr": ("त्यासाठी खाते किंवा पासवर्ड लागत नाही. ही लिंक {days} दिवस चालेल.",
           "कृपया हा ईमेल कोणालाही पुढे पाठवू नका. ज्यांच्याकडे ही लिंक असेल, ते तुमच्या नावाने कागदपत्रे पाठवू शकतात.",
           "{reply}",
           "तुम्ही या वकिलांना ओळखत नसाल, तर या ईमेलकडे दुर्लक्ष करा."),
}
