"""Identify current, source-backed requests independently of any model answer.

An obligation owns its deadline. A date elsewhere in the message is not
evidence. The same extraction is used to classify and to register reminders.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from mail_amounts import current_balance, explicit_balance
from mail_security import SECRET_REQUEST, NEGATED
from mail_content import active_text, for_model, serbian_latin
from mail_timing import Deadline, DIRECT_DAY, DEADLINE_CLOCK, earliest_deadline, parse_action_due


def words(pattern):
    return re.compile(r'\b(?:' + pattern + r')\b', re.I)


NON_REQUIRED = words(
    r'optional(?:ly)?|voluntary|if (?:you (?:want|wish|would like|are interested|choose)|desired|interested)|'
    r'no (?:further |additional )?(?:reply|response|confirmation|action|feedback|payment) '
    r'(?:is )?(?:required|needed|necessary)|no need to (?:reply|respond|confirm|review|pay)|'
    r'not (?:required|mandatory)|do not (?:reply|respond)|don[\'’]t (?:reply|respond)|'
    r'you (?:do not|don[\'’]t) (?:have|need) to|only if|ako [žz]elite|ако желите|'
    r'(?:nije|није) (?:potrebn\w*|neophodn\w*|потребн\w*|неопходн\w*)'
)
RESOLVED = words(
    r'(?:already|now|has been|is|was) (?:resolved|settled|complete[dt]?|confirmed|cancell?ed|closed)|'
    r'(?:case|issue|request) (?:is )?closed|confirmed to be yours|confirmed (?:it|that .{1,60}) was (?:you|yours)|'
    r'we (?:have )?received your (?:documents|response|payment|reply)|all done|everything is settled|'
    r'no (?:further |additional )?(?:action|reply|response|confirmation) (?:is )?(?:needed|required|necessary)|'
    r'nothing to do|no need to (?:reply|respond)|you (?:do not|don[\'’]t) need to reply|'
    r'(?:termin|rezervacija|poseta) je potvr[đd]en\w*|(?:термин|резервација) је потврђен\w*'
)
WITHDRAWN = words(
    r'(?:please )?(?:disregard|ignore|cancel) (?:my |our |that |the |your )?(?:last |previous |earlier )?'
    r'(?:request|deadline|reminder|instructions?|message)|'
    r'(?:action|request|confirmation|reply|payment) (?:is )?no longer (?:needed|required|necessary)|'
    r'(?:already on file|we have everything we need|you can disregard (?:this|that))|'
    r'zanemarite (?:prethodn\w* )?(?:zahtev|poruku)|занемарите (?:претходн\w* )?(?:захтев|поруку)'
)
HISTORICAL = words(
    r'we (?:had )?(?:asked|requested)|you (?:had )?(?:asked|replied|confirmed|submitted)|'
    r'(?:original|previous|old|replaced|former) (?:deadline|due date|payment|invoice|request)|'
    r'disregard|ignore (?:the|our|your) (?:previous|earlier)|no longer|already (?:paid|received|confirmed)|'
    r'for example|example (?:email|message|only)|sample (?:message|email)|'
    r'primer poruke|пример поруке|raniji rok|prethodni rok'
)
EDUCATION = words(
    r'(?:example|sample|tutorial|simulation|practice|how to (?:spot|identify|recognize|avoid|prevent)|'
    r'learn (?:how|to)|security tips|cybersecurity (?:news|newsletter)|training exercise|'
    r'no incident (?:concerns|affects) you\w*)'
)
SALES = words(
    r'discount|promo(?:tional)? code|coupon|voucher|flash sale|limited.time offer|shop now|'
    r'claim your (?:deal|discount|offer|reward|free)|redeem (?:this|your)|save (?:up to )?\d+|'
    r'(?:shop|browse) (?:the |our )?(?:new |latest )?collection|last chance sale|special offer|clearance sale|optional sale|popust\w*|poru[čc]ite odmah|'
    r'iskoristite (?:ponud\w*|akcij\w*)|попуст\w*|купон\w*'
)
BULLETIN = words(
    r'(?:community|weekend) roundup|(?:optional|customer) (?:meetup|survey)|newsletter|(?:daily|weekly|monthly) (?:news|digest|bulletin|roundup)|suggested (?:connections|posts|friends)|'
    r'people you may know|recommended for you|(?:watch|streaming|is) live|new videos?|'
    r'new posts? from|new reactions?|reacted to your|likes? your (?:photo|post)|social updates|view (?:the )?full story|weekly articles|optional survey|'
    r'anketa|nedeljni pregled|preporu[čc]eno za vas|билтен|анкета'
)
PERSONAL_NOTE = words(
    r'sent you a (?:message|file)|replied to your|mentioned you|commented on your|'
    r'potvrda (?:porud[žz]bine|rezervacije|kupovine)|потврда резервације'
)
RECEIPT = words(
    r'payment (?:received|successful|confirmation|processed|complete)|(?:your )?(?:order|booking|appointment|reservation) '
    r'(?:is |was |has |has been )?(?:confirmed|shipped|placed|dispatched|delivered|on (?:its|the) way|confirmation|cancell?ed|rejected)|'
    r'(?:your |the )?(?:order|reservation|booking) (?:number|no\.?|id|details|status|cancellation)|'
    r'(?:your |the )?application (?:has been |was |is )?received|received your (?:application|documents)|'
    r'thank you for (?:your |the )?(?:order|purchase|payment)|refund (?:was |has been |is )?(?:issued|processed|approved)|'
    r'(?:shipment|parcel|package) (?:is |will be |was |has been )?(?:delivered|sent|shipped|dispatched|arriving|on (?:its|the) way)|'
    r'(?:payment|your|order|purchase) receipt|your (?:visit|appointment) is scheduled|for your records|'
    r'po[šs]iljk\w+ je (?:poslat\w*|isporu[čc]en\w*)|porud[žz]bin\w+ je potvr[đd]en\w*|'
    r'potvr[đd]en\w* porud[žz]bin\w*|hvala (?:vam )?na (?:kupovini|porud[žz]bini|uplati)|'
    r'primili smo va[šs]\w* (?:narud[žz]bin\w*|porud[žz]bin\w*|dokument\w*|prijav\w*)|'
    r'(?:narud[žz]bin\w*|porud[žz]bin\w*) (?:je )?(?:otkazan\w*|odbijen\w*|poslat\w*|isporu[čc]en\w*)|'
    r'(?:broj|status|detalji) (?:narud[žz]bin\w*|porud[žz]bin\w*)|pretplata je obnovljena|subscription (?:was |has been )?renewed'
)

BILL_SUBJECT = words(
    r'invoices?|bills?|billing statement|e[- ]?ra[čc]un|ra[čc]un (?:za|br)|faktura|рачун за|е[- ]?рачун|'
    r'фактура|сч[её]т к оплате'
)
PAYMENT_DUE = words(
    r'payment (?:due(?: date)?|deadline)|due date|pay(?:ment)? by|(?:must |to )?be paid by|pay before|due by|due on|'
    r'(?:bill|invoice|amount|payment|balance|install?ment) (?:is |will be )?due|'
    r'rok (?:za )?uplat[eu]|rok (?:za )?pla[ćc]anja|(?:platiti|uplatiti|platite|uplatite) do|'
    r'datum dospe[ćc]a|valuta pla[ćc]anja|датум доспећа|рок (?:за )?уплат[еу]|'
    r'рок (?:за )?плаћања|(?:платити|уплатити|платите|уплатите) до'
)
PAYMENT_CONTEXT = words(
    r'amount (?:payable|due)|balance due|payment (?:due|deadline|reminder)|pay (?:before|by)|'
    r'(?:invoice|bill|balance|payment|install?ment) (?:is |will be )?due|'
    r'must be paid|(?:remaining|outstanding) balance|'
    r'iznos za (?:uplatu|pla[ćc]anje)|rok (?:za )?uplat[eu]|rok pla[ćc]anja|рок (?:за )?уплат[еу]|'
    r'износ за (?:уплату|плаћање)|dugovanj\w*|дуговањ\w*'
)
WAIVED = words(
    r'no (?:further )?payment (?:is )?(?:necessary|required|needed|due)|nothing (?:left )?to pay|'
    r'pla[ćc]anje nije potrebno|uplata nije potrebna|no (?:outstanding|remaining) balance|'
    r'nemate (?:preostalih )?dugovanja|nema (?:preostalog )?duga'
)
PAID = words(
    r'paid in full|payment (?:received|successful|has been received)|no payment (?:is )?(?:required|needed)|'
    r'(?:bill|invoice) (?:was |is |has been )?paid|zero balance|nothing (?:left )?to pay|'
    r'ra[čc]un je (?:u potpunosti )?pla[ćc]en|uplata je (?:evidentirana|primljena)|'
    r'рачун је плаћен|уплата је (?:евидентирана|примљена)'
)
AUTOMATIC = words(
    r'(?:will be|is being|has been) (?:automatically (?:charged|debited|paid|deducted|collected)|'
    r'(?:charged|debited|collected|paid|deducted) automatically)|(?:automatic payment|autopay|direct debit) '
    r'(?:is |has been )?(?:scheduled|enabled|active|set up)|we will (?:automatically )?(?:charge your|debit your)|'
    r'(?:pla[ćc]en\w*|napla[ćc]en\w*) automatski|automatsk\w* (?:pla[ćc]anje|naplata) je (?:uklju[čc]en\w*|aktivn\w*)|'
    r'bi[ćc]e automatski (?:napla[ćc]en\w*|zadu[žz]en\w*)|биће аутоматски наплаћен\w*'
)
OWING = words(
    r'remaining balance|(?:must|needs to) be paid|unpaid|outstanding (?:balance|invoice|payment)|balance (?:is )?outstanding|still owe|'
    r'nepla[ćc]en\w*|neizmiren\w*|неплаћен\w*|неизмирен\w*'
)
OVERDUE_BALANCE = words(
    r'(?:balance|payment|invoice|bill|amount|debt) (?:is |remains |was |has become )?(?:overdue|past[ -]due)|'
    r'(?:overdue|past[ -]due) (?:balance|payment|invoice|bill|debt)|'
    r'kasnite sa (?:uplatom|pla[ćc]anjem)|rok za uplatu je istekao|'
    r'касните са (?:уплатом|плаћањем)|рок за уплату је истекао'
)
FAILED_PAYMENT = words(
    r'(?:your )?(?:payment|card|automatic renewal|automatic payment|direct debit|renewal payment) '
    r'(?:(?:has|was|is|has been) )?(?:failed|declined|unsuccessful|rejected)|'
    r'(?:could not|couldn[’\']t|unable to|failed to) (?:charge|process|collect) (?:your|the) (?:card|payment)|'
    r'(?:neuspe[šs]n\w*|odbijen\w*) (?:naplata|uplata|pla[ćc]anje)|неуспешн\w* плаћање'
)
SERVICE_WARNING = words(
    r'your (?:(?:\w+[ -]){0,3})?(?:service|connection|subscription|account|access) '
    r'(?:will be|is scheduled to be|is about to be) (?:disconnected|suspended|terminated|cut off|disabled|restricted|closed)'
)

SECURITY_SUBJECT = words(
    r'security (?:alert|notification|notice)|new sign[ -]?in|unusual sign[ -]?in|suspicious (?:login|activity)|'
    r'unauthori[sz]ed\s+(?:login|access)|obave[šs]tenje\s+o\s+bezbednosti|обавештење\s+о\s+безбедности|'
    r'bezbednosno upozorenje|безбедносно упозорење|upozorenje o sigurnosti|уведомление о безопасности'
)
SECURITY_EVENT = words(
    r'(?:new|suspicious|unusual|unauthori[sz]ed|unrecogni[sz]ed|unexpected|unknown|blocked) '
    r'(?:device (?:just )?signed in|sign[ -]?in|login|access|activity)|'
    r'signed (?:in (?:on|from|to)|into your account)|logged (?:in to|into) your account|'
    r'(?:someone|an? (?:new|unknown) device) (?:has |just )?(?:tried to )?(?:sign|log)(?:ed)? in|'
    r'(?:accessed|connected to) your account from (?:a|an) (?:new|unfamiliar|unknown) (?:browser|device)|'
    r'(?:account )?password (?:(?:was |has been )(?:just )?reset|(?:was |has been )?(?:just )?changed)|'
    r'(?:recovery (?:email|phone|number|address)|email address|phone number|two.factor authentication) '
    r'(?:has been |was |is )?(?:just )?(?:changed|added|removed|disabled)|'
    r'(?:account|credentials) (?:was |has been |were )?(?:compromised|hacked)|'
    r'(?:we (?:have )?(?:locked|blocked) your account|your account (?:is|has been|was) locked)|'
    r'nov[aeiou] prijav\w*|(?:nov\w*|nepoznat\w*) ure(?:đ|dj)aj\w*|'
    r'prijav(?:ljivanje|a|e|ili ste se|ljen\w*) (?:na|sa|u) (?:va[šs]\w* )?(?:nalog\w*|ure(?:đ|dj)aj\w*|nov\w*)|'
    r'neobi[čc]n\w* aktivnost\w*|sumnjiv\w* aktivnost\w*|'
    r'lozinka je promenjena|нов[аеи] пријав\w*|необичн\w* активност\w*|сумњив\w* активност\w*|'
    r'лозинка је промењена|новый вход|подозрительн\w* активност\w*'
)
PERSONAL_EVENT = words(
    r'your (?:account|password|device|profile|security|recovery)|we (?:have )?(?:detected|noticed|blocked)|'
    r'if (?:this|it) (?:was|is)(?: not|n[’\']t) you|if you did(?: not|n[’\']t)|'
    r'va[šs]\w* (?:nalog\w*|profil\w*|lozink\w*)|ваш\w* (?:налог\w*|профил\w*|лозинк\w*)|'
    r'(?:otkriven\w*|откривен\w*) (?:je|је)|na (?:va[šs]\w* )?nalog\w*|'
    r'ako (?:ovo |to )?(?:niste|nije|ste)|prijavili ste se|da li ste (?:to|vi)|ako se niste'
)
EVENT_EXCLUSION = words(
    r'(?:no|never|not|without) (?:evidence of )?(?:an? )?(?:new|suspicious|unexpected|unauthori[sz]ed|unusual|unrecogni[sz]ed)|'
    r'(?:when|whenever) (?:a |an )?(?:new|unknown|unfamiliar) device signs in|'
    r'if (?:we detect |there is )?(?:an? )?(?:new|suspicious|unauthori[sz]ed|unusual|unrecogni[sz]ed)|'
    r'if (?:your|the) password (?:is|was) (?:changed|reset)|'
    r'(?:ako|kada|ukoliko) (?:se )?(?:neko |korisnik )?(?:prijavi|prijavljuje)|'
    r'nema (?:dokaza o |znakova )?(?:sumnjiv\w*|neuobi[čc]ajen\w*) aktivnosti|'
    r'we (?:will|can) (?:let you know|notify you|alert you)|alert (?:settings|examples)|'
    r'case (?:is )?closed|confirmed to be yours|confirmed (?:it|that .{1,65}) was (?:you|yours)|'
    r'no incident|issue (?:was |is )?resolved|example|sample email'
)
INFORMATIONAL = words(
    r'(?:meeting|appointment|interview|visit) (?:is |was |has been )?(?:scheduled|booked|set for)|'
    r'(?:sastanak|termin|razgovor|poseta|pregled|rezervacija) (?:je )?(?:potvr[đd]en\w*|zakazan\w*)|'
    r'(?:po[šs]iljka|paket) (?:je |vam je )?(?:predat\w*|isporu[čc]en\w*|poslat\w*)|'
    r'we (?:detected|found|noticed) no (?:evidence of )?(?:suspicious|unusual|unauthori[sz]ed)|'
    r'(?:when|whenever|if) (?:a |an )?(?:new|unknown|unfamiliar) device signs in|'
    r'your password (?:has not|hasn[’\']t|was not|wasn[’\']t) (?:been )?changed'
)
OTHER_PERSON = words(
    r'(?:i|we) (?:already |just |have )?(?:asked|told|reminded) (?:the |our |my )?(?!you\b)\w+ to|'
    r'(?:(?:i|we|he|she|they)(?: will|[’\']ll| plan to| intends? to| (?:am|is|are) going to)|'
    r'(?!(?:you|who|when|how|what|which|where|why)\b)\w+ will) (?:also |then |personally )?'
    r'(?:send|submit|sign|call|respond|reply|confirm|pay|share|review|forward|return|let you know)|'
    r'(?:on|ona|ono|oni|one) [ćc]e (?:vam |ti )?(?:poslati|dostaviti|odgovoriti|potvrditi|potpisati)'
)
RECIPIENT_QUESTION = words(
    r'(?:can|could|will|would|do|did|are|have|should) you|your (?:opinion|preference|thoughts)|'
    r'what do you (?:think|prefer)|da li (?:vam|ti|ste|mo[žz]ete)|mo[žz]e[šs] li'
)
CODE_CONTEXT = words(
    r'otp|passcode|password reset code|one[ -]time (?:password|pin|(?:access |login )?code)|'
    r'(?:access|sign[ -]?in|login|verification|authentication|security|confirmation|temporary) (?:pin|code)|'
    r'code (?:is|was|expires|for (?:login|verification))|'
    r'(?:jednokratni|verifikacioni|sigurnosni) kod|kod za (?:prijavu|potvrdu|verifikaciju|preuzimanje)|'
    r'(?:једнократни|верификациони|сигурносни) код|код за (?:пријаву|потврду|верификацију)'
)
CODE_VALUE = re.compile(r'\b(?:\d[- ]?){3,7}\d\b|\b(?=[\w-]{4,20}\b)(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]+\b')
CODE_NOTICE = words(
    r'do not share|never share|don[’\']t share|valid for|will expire|it expires|'
    r'code has expired|code expires|requested|ne delite|va[žz]i|не делите|важи'
)

# Each group gives a safe fallback verb when the model mistakes a pending
# request for a completed one. All text below is matched against source only.
VERBS = {
    'reply': r'reply|respond|tell me|tell us|let (?:me|us) know|answer|odgovorite|odgovori|javite|javi|одговорите|одговори|јавите|јави|odgovoriti|јавити|javiti|одговорити',
    'confirm': r'confirm|acknowledge|rsvp|potvrdite|potvrdi|потврдите|потврди|potvrditi|потврдити',
    'sign': r'review and return|sign(?: and return)?|potpi[šs](?:ite|ete|i|e[šs])|потпиш(?:ите|ете|и|еш)|potpisati|потписати',
    'submit': r'submit|complete|fill (?:in|out)|upload|dostavite|dostavi|popunite|popuni|доставите|достави|попуните|попуни|dostaviti|popuniti|доставити|попунити',
    'send': r'send|provide|return|forward|e-?mail|po[šs]alj(?:ite|ete|i|e[šs])|пошаљ(?:ите|ете|и|еш)|poslati|проследити|proslediti|послати',
    'approve': r'approve|authorize|odobrite|odobri|одобрите|одобри|odobriti|одобрити',
    'review': r'review(?:ing)?|check|compare|pregleda(?:te|jte|j|[šs])|prover(?:ite|i[šs]|i)|прегледа(?:те|јте|ј|ш)|провер(?:ите|иш|и)|pregledati|proveriti|проверити|прегледати',
    'pickup': r'collect|pick up|preuzmite|preuzmi|преузмите|преузми',
    'update': r'update|correct|verify|a[žz]uriraj(?:te)?|ажурирај(?:те)?',
    'payment': r'pay|settle|platite|uplatite|платите|уплатите',
}
PREFIX = (
    r'please(?:,)?|kindly|could you(?: please)?|would you(?: please)?|can you(?: please)?|'
    r'you (?:must|need to|are required to)|i need you to|we need you to|'
    r'(?:a |an )?(?:gentle |friendly )?reminder to|(?:would|do) you mind|'
    r'(?:molim|molimo|молим|молимо)(?: (?:vas|te|вас|те))?,?(?: (?:da|да))?|'
    r'(?:da li mo[žz](?:e[šs]|ete)(?: da)?|(?:da li )?(?:biste li|biste mogli da|mo[žz](?:e[šs]|ete) li(?: da)?)|potrebno je da)(?: (?:mi|nam))?|'
    r'(?:да ли може(?:те|ш)(?: да)?|(?:да ли )?(?:бисте ли|бисте могли да|може(?:те|ш) ли(?: да)?)|потребно је да)(?: (?:ми|нам))?'
)
DIRECT = re.compile(
    r'(?:^|(?:^|\b)(?P<prefix>'
    + PREFIX
    + r')\s+|\baction required\s*[:\-]\s*)'
    + r'(?:'
    + '|'.join(f'(?P<{k}>{v})' for k, v in VERBS.items())
    + r')\b',
    re.I,
)
ACTION_DUE = words(r'by|before|no later than|within|do|najkasnije do|u roku od|до|најкасније до|у року од')
PARCEL = words(r'parcel|package|shipment|locker|paket\w*|po[šs]iljk\w*|пакет\w*|пошиљк\w*')
DIGITAL = words(
    r'software|download|firmware|installer|softversk\w*|instalacion\w*|'
    r'софтверск\w*|инсталацион\w*|datotek\w*|датотек\w*'
)
OBJECT = words(
    r'(?:your|the|this|our|my|an?|attached|signed|updated|completed) '
    r'(?:\w+ ){0,3}(?:proposal|document|contract|draft|report|application|form|agreement|invoice|lease|'
    r'address|information|copy|credentials|file|plan|time|date|availability|assignment|response|order|details|'
    r'account|booking|appointment|reservation|participation|application|attendance)|'
    r'comments|feedback|request|documents|signature|proof|changes|corrections|photos?|questionnaire|'
    r'receipt of (?:this|the)|adresu|адресу|e-?mail address|'
    r'dokument\w*|ugovor\w*|predlog\w*|izve[šs]taj\w*|termin\w*|bud[žz]et\w*|ponudu|'
    r'понуду|буџет\w*|budget|'
    r'документ\w*|уговор\w*|предлог\w*|извештај\w*|термин\w*'
)
OPTIONAL_CTA = words(
    r'(?:email|marketing|notification) preferences|leave (?:a|us a|your) review|'
    r'customer satisfaction|how (?:we|i) did|your (?:experience|purchase) with|'
    r'help us improve|rate (?:us|your)|unsubscribe|odjavite se|одјавите се|'
    r'claim (?:your|a) (?:discount|coupon|gift|reward)|enter (?:the|our) (?:contest|giveaway)'
)
REQUEST_CONTEXT = words(
    r'required|mandatory|must|lose your|keep your (?:place|appointment|access)|will be (?:cancell?ed|released|returned)|obavez\w*|обавез\w*'
)
IMMEDIATE = words(r'asap|immediately|as soon as possible|right now|without delay|hitno|odmah|хитно|одмах')
SENTENCE = re.compile(r'(?<=[!?;])\s+|(?<=\.)\s+(?!(?:at|u|у)\s+\d{1,2}:)(?=[^\W\d_])|\n+')
WHEN = re.compile(
    r'\s*(?:(?:date|is|je|је)\s*)?[:=\-]?\s*(?:(?:is|je|је)\s+)?'
    r'(?:(?P<cue>on|by|before|within|do|до|u roku od|у року од)\s+)?',
    re.I,
)
REFUTE = words(r'not|never|no|if|unless|without|avoid|prevent|nemojte|немојте')
ACCESS_CHECK = words(
    r'check your (?:account|security)|review (?:this|your|the) (?:login|sign.in|activity|security)|'
    r'confirm (?:it was|if this was|whether this was) you'
)
SENSITIVE = words(
    r'bank (?:account|details)|password|credit card|payment method|billing (?:details|information)|'
    r'lozink\w*|лозинк\w*|card details|verification code|security code'
)


def clauses(text):
    """Unfold common soft wraps without joining unrelated dates on other lines."""
    text = re.sub(r'[^\S\n]+', ' ', text)
    text = re.sub(r' *\n+ *(?=(?:by|before|within|at|do|u roku od|до|у року од|u|у)\s)', ' ', text, flags=re.I)
    text = re.sub(
        r'\b(by|before|within|at|do|do sutra|do danas|до|u|у|due|deadline|dospeća|uplatu|уплату)'
        r'([ :]*?)\n+ *(?=[\dA-Za-zА-Яа-я])',
        r'\1\2 ',
        text,
        flags=re.I,
    )
    text = re.sub(
        r'\b(please|kindly|confirm|send|your|the|an|a|molimo|vas|молимо|вас|da|да) *\n+ *',
        r'\1 ',
        text,
        flags=re.I,
    )
    text = re.sub(r'([:]) *\n+ *(?=\d{1,4}[-.])', r'\1 ', text)
    # A Serbian ordinal day before a named month is not a sentence boundary.
    text = re.sub(r'\b(\d{1,2})\. +(?=[^\W\d_]{3,12}\.? +\d{4}\b)', r'\1 ', text)
    return [s.strip(' \t*•-') for s in SENTENCE.split(text) if s.strip()]


@dataclass(frozen=True)
class Demand:
    kind: str
    deadline: Deadline | None = None
    immediate: bool = False
    sensitive: bool = False
    request: str = ''


@dataclass(frozen=True)
class Evidence:
    demands: tuple[Demand, ...]
    security: bool
    credential_request: bool
    code: bool
    paid: bool
    balance: str | None
    automatic: bool
    resolved: bool
    receipt: bool
    promotion: bool
    bulletin: bool
    direct: bool
    bulk: bool
    failed_payment: bool = False
    account_event: str = ''
    waived: bool = False
    informational: bool = False

    @property
    def dates(self):
        return list(dict.fromkeys(d.deadline for d in self.demands if d.deadline))

    @property
    def earliest(self):
        return earliest_deadline(self.dates)

    @property
    def routine_bulk(self):
        return bool((self.bulletin or self.promotion) and not (self.receipt or self.direct))

    @property
    def protected(self):
        return bool(self.demands or self.security or self.credential_request or self.code)


def clause_deadline(tail, received, now):
    """A time after 'at/on' usually describes an event rather than a reply cutoff."""
    for cue in ACTION_DUE.finditer(tail):
        if not tail[cue.end() :].startswith(' '):
            continue
        parsed = parse_action_due(tail[cue.end() :], cue.group(), received, now)
        if parsed:
            return parsed
    if day := DIRECT_DAY.search(tail):
        # In "confirm whether you can attend tomorrow", tomorrow modifies
        # attendance. The explicit "by" form was already checked above.
        if re.search(
            r'\b(?:attend|come|join|meet|available|arrive|happening|scheduled|'
            r'prisustv\w*|do[ćc]i|u[čc]estv\w*)\b',
            serbian_latin(tail[: day.start()]),
            re.I,
        ):
            return None
        rest = tail[day.end() :].strip(' .,')
        if not rest or DEADLINE_CLOCK.fullmatch(' ' + rest):
            return parse_action_due(tail[day.start() :], '', received, now)
    return None


AWAITING = words(
    r'(?:still )?(?:waiting for|awaiting|need) your '
    r'(?P<item>approval|signature|response|confirmation|reply|answer|feedback|decision)|'
    r'need (?:an? )?(?:yes or no|answer|response|decision|reply) from you'
)
# A choice or availability question asks for a reply even without an
# imperative verb. Mailshots frequently put rhetorical questions in headings.
PERSONAL_QUESTION = words(
    r'which (?:one |option |time |day )?(?:would |do )?you prefer|'
    r'(?:does|would) (?:either|that|this|it|one of (?:these|those)) (?:work|be (?:ok|fine)) for you|'
    r'are you (?:free|available|able to join)|can you (?:come|attend|join)|'
    r'(?:da li )?(?:vam|ti) odgovara|odgovara li (?:vam|ti)|'
    r'(?:da li ste|jeste li|da li si|jesi li) slobod\w*|koji (?:vam|ti) termin odgovara'
)
FOLLOWING_DATE = re.compile(
    r'^(?:(?P<revised>(?:this|that|the|your|our) (?:deadline|due date) (?:was|has been|is) '
    r'(?:extended|changed|moved|postponed)(?: (?:until|to))?)|'
    r'(?:(?:response|reply|submission|confirmation) )?deadline|rok za (?:odgovor|potvrdu))'
    r'\b\s*(?:(?:is|je|by)\b\s*)?[:\-]?\s*',
    re.I,
)


def with_following_date(request, following, received, now):
    """An adjacent, explicitly labeled cutoff can complete a request."""
    if not (label := FOLLOWING_DATE.match(following)):
        return request
    if request.deadline and not label['revised']:
        return request
    date = parse_action_due(following[label.end() :], '', received, now)
    # An extension without an exact replacement date invalidates the old one.
    return replace(request, deadline=date)


def request_in(line, subject, received, now, *, bulk=False, parcel=False):
    if (
        NON_REQUIRED.search(line)
        or EDUCATION.search(line)
        or HISTORICAL.search(line)
        or SALES.search(line)
        or OPTIONAL_CTA.search(line)
    ):
        return
    if (
        (waiting := AWAITING.search(line))
        and not REFUTE.search(line[max(0, waiting.start() - 36) : waiting.start()])
        and not (bulk and waiting['item'] == 'feedback' and not REQUEST_CONTEXT.search(line))
    ):
        item = waiting['item']
        kind = {'approval': 'approve', 'signature': 'sign', 'confirmation': 'confirm'}.get(item, 'reply')
        yield Demand(kind, clause_deadline(line[waiting.end() : waiting.end() + 240], received, now))
    if (
        not bulk
        and '?' in line
        and PERSONAL_QUESTION.search(serbian_latin(line))
        and not DIRECT.search(line)
        and not OTHER_PERSON.search(line)
    ):
        # The proposed event time isn't itself a reply deadline.
        yield Demand('reply', request=line[:145])
    # Reuse clause-level flags for long lists of requests.
    object_present = bool(OBJECT.search(line) or REQUEST_CONTEXT.search(line))
    immediate = bool(IMMEDIATE.search(line))
    sensitive = bool(SENSITIVE.search(line))
    access_check = bool(ACCESS_CHECK.search(line))
    for request in DIRECT.finditer(line):
        prefix = line[max(0, request.start() - 140) : request.start()].strip()
        if (
            REFUTE.search(prefix[-32:])
            or re.search(r'\b(?:said|asked|told|wrote|was asked)\b', prefix, re.I)
            or re.search(r'\b(?:you can|feel free to)\b', prefix, re.I)
        ):
            continue
        kind = request.lastgroup
        verb = request.group(kind).casefold()
        if not request.group('prefix') and (
            verb in ('email', 'e-mail', 'reviewing') or verb.endswith(('ti', 'ти'))
        ):
            continue
        tail = line[request.end() : request.end() + 240]
        if kind == 'pickup' and (not parcel or DIGITAL.search(subject + ' ' + line)):
            continue
        if kind == 'payment' and re.match(r'\s+(?:attention|a visit|it forward)\b', tail, re.I):
            continue
        if kind in ('review', 'confirm') and access_check:
            continue
        due = clause_deadline(tail, received, now)
        real = object_present or kind == 'pickup'
        if not real and bulk:
            continue
        if not due and not real and kind not in ('reply', 'confirm', 'sign', 'submit', 'approve', 'payment'):
            continue
        if not due and not request.group('prefix') and not real:
            continue
        # Retain a short local span for checking that the wording names the
        # right action. This text is never persisted as evidence.
        excerpt = line[request.start(kind) : request.start(kind) + 145]
        yield Demand(kind, due, immediate, sensitive, excerpt)


def payment_in(line, received, now):
    if HISTORICAL.search(line) or NON_REQUIRED.search(line) or EDUCATION.search(line) or SALES.search(line):
        return
    for cue in PAYMENT_DUE.finditer(line):
        rest = line[cue.end() : cue.end() + 110]
        when = WHEN.match(rest)
        yield parse_action_due(rest[when.end() :], when['cue'] or '', received, now)


def cutoff_in(line, received, now):
    if EDUCATION.search(line) or NON_REQUIRED.search(line) or HISTORICAL.search(line):
        return None
    warning = SERVICE_WARNING.search(line)
    if not warning or REFUTE.search(line[: warning.start()]):
        return None
    tail = line[warning.end() : warning.end() + 140]
    when = WHEN.match(tail)
    parsed = parse_action_due(tail[when.end() :], when['cue'] or '', received, now)
    if parsed:
        return 'Service disconnection: ' + parsed[0], parsed[1]
    if immediate := IMMEDIATE.match(tail.strip()):
        return 'Service disconnection: ' + immediate.group(), None
    return None


def describe_event(evidence, line, account_text):
    """Distinguish a reported attempt from a successful login."""
    if re.search(r'password|lozinka', evidence, re.I):
        return 'password'
    elif re.search(r'locked|blocked your account', evidence, re.I):
        return 'locked'
    elif re.search(r'recovery', evidence, re.I):
        return 'recovery'
    elif re.search(r'two.factor authentication', evidence, re.I):
        return 'two-factor'
    elif re.search(r'sign[ -]?in|signed|login|log(?:ged)? in|prijav', evidence, re.I):
        if re.search(
            r'\b(?:blocked (?:the |an? )?(?:(?:unusual|suspicious|unauthori[sz]ed) )?(?:attempt|login|sign.in)|attempt was blocked)\b',
            account_text,
            re.I,
        ):
            return 'blocked'
        elif re.search(r'\b(?:attempt\w*|tried|blocked|poku[šs]aj\w*)\b', line, re.I):
            return 'attempt'
        else:
            return 'login'
    return 'activity'


def account_signals(title, lines, clean, code, bulletin):
    """Review the full current body even if a separate request was withdrawn."""
    account_event = ''
    credential = False
    # Conditional advice is common in legitimate alerts. A case closure
    # disables a historical event, but never a separate explicit new event.
    # Keep timing in the original script, but share account patterns between
    # Latin, Cyrillic and mixed-script notices. A code and a real alert can coexist.
    account_text = serbian_latin(clean)
    account_title = serbian_latin(title)
    closed_at = max(
        (
            i
            for i, line in enumerate(lines)
            if re.search(
                r'\b(?:case (?:is )?closed|confirmed to be yours|'
                r'confirmed (?:it|that .{1,65}) was (?:you|yours)|'
                r'issue (?:is |was )?resolved)\b',
                line,
                re.I,
            )
        ),
        default=-1,
    )
    # A withdrawal of an unrelated request must not hide an account event.
    educational = bool(EDUCATION.search(account_text) or EDUCATION.search(account_title))
    personal_context = bool(PERSONAL_EVENT.search(account_text))
    # Subject-only events cannot reopen an explicitly closed incident.
    titles = [] if closed_at >= 0 else clauses(title)
    for index, original in enumerate(lines + titles):
        line = serbian_latin(original)
        if EDUCATION.search(line) or EVENT_EXCLUSION.search(line) or HISTORICAL.search(line):
            continue
        for secret in SECRET_REQUEST.finditer(line):
            # Entering a one-time code in a sign-in flow is distinct from
            # replying with one. Never suggest either action in a summary.
            entering = re.match(r'(?:enter|unesite)\b.*\b(?:code|kod)\b', secret.group(), re.I)
            if not (code and entering) and not NEGATED.search(
                line[max(0, secret.start() - 80) : secret.start()]
            ):
                credential = True
        event = SECURITY_EVENT.search(line)
        if not event:
            continue
        personal = bool(PERSONAL_EVENT.search(line) or personal_context)
        if (
            index <= closed_at
            or (educational and not PERSONAL_EVENT.search(line))
            or (bulletin and not personal)
        ):
            continue
        if (
            personal
            or SECURITY_SUBJECT.search(account_title)
            or (
                index >= len(lines)
                and re.search(
                    r'\b(?:new|unusual|unrecogni[sz]ed|suspicious|nov\w*) (?:device|login|sign[ -]?in|prijav\w*)\b',
                    account_title,
                    re.I,
                )
            )
        ):
            if not account_event:
                account_event = describe_event(event.group(), line, account_text)
    return account_event, credential


@dataclass(frozen=True)
class Billing:
    context: bool
    settled: bool
    paid: bool
    waived: bool
    automatic: bool
    failed: bool
    balance: str | None
    demands: tuple[Demand, ...]


NEW_BILL = words(
    r'(?:new|current|next|second|final|remaining) (?:invoice|payment|bill|install?ment)|'
    r'(?:novi|slede[ćc]i) ra[čc]un|(?:slede[ćc]a|naredna) rata'
)
HYPOTHETICAL_PAYMENT = words(
    r'(?:if|unless|when|in case|ukoliko|ako) (?:your |the |this |an? |you |we |va[šs]\w* )?'
    r'(?:payment|invoice|bill|card|autopay|direct debit|automatic payment|already paid|have paid|'
    r'have already paid|ste|uplata|ra[čc]un)'
)


def billing_signals(current, text, context, received, now):
    """A failed charge or remaining balance can coexist with an earlier receipt."""
    labeled = current_balance(text)
    balance = labeled or explicit_balance(text)
    zero = bool(balance and balance[1][0] == '0.00')
    actual = [
        line
        for line in map(serbian_latin, current)
        if not (HYPOTHETICAL_PAYMENT.search(line) or EDUCATION.search(line))
    ]
    waived = any(WAIVED.search(line) for line in actual)
    receipt_at = max((i for i, line in enumerate(actual) if PAID.search(line)), default=-1)
    paid = bool(receipt_at >= 0 or zero or waived)
    automatic = any(AUTOMATIC.search(line) for line in actual)
    failed = any(FAILED_PAYMENT.search(line) and not HISTORICAL.search(line) for line in actual)
    later_payment = any(
        NEW_BILL.search(line)
        and (PAYMENT_DUE.search(line) or OWING.search(line))
        and not (HISTORICAL.search(line) or PAID.search(line))
        for line in actual
    )
    overdue = any(
        OVERDUE_BALANCE.search(line)
        and not (
            HISTORICAL.search(line)
            or EDUCATION.search(line)
            or re.search(r'\b(?:not|no) (?:overdue|past due)\b', line, re.I)
        )
        for line in current
    )
    # A receipt can refer to an earlier installment. A zero current balance
    # takes precedence over an invoice total or the label "remaining balance".
    unpaid = any(OWING.search(line) and not (HISTORICAL.search(line) or WAIVED.search(line)) for line in actual)
    if zero or (waived and not later_payment):
        unpaid = overdue = False
    elif not automatic and (
        later_payment or (labeled and (not paid or current_balance('\n'.join(actual[receipt_at + 1 :]))))
    ):
        unpaid = True
    billing = bool(BILL_SUBJECT.search(context) or PAYMENT_CONTEXT.search(text) or overdue or failed or labeled)
    demands = []
    if billing and (failed or overdue or unpaid):
        demands.append(Demand('payment', immediate=overdue))
    settled = bool((paid or automatic) and not (failed or overdue or unpaid))
    if billing and not settled:
        for line in current:
            if HYPOTHETICAL_PAYMENT.search(serbian_latin(line)):
                continue
            demands.extend(Demand('payment', due) for due in payment_in(line, received, now))
            if not (paid or automatic) and re.search(r'\b(?:amount|balance) due\b', line, re.I):
                demands.append(Demand('payment'))
    return Billing(
        context=billing,
        settled=settled,
        paid=paid,
        waived=waived,
        automatic=automatic,
        failed=failed,
        balance=balance[0] if balance else None,
        demands=tuple(demands),
    )


def detect(subject, body, received, now, *, bulk=False):
    """Compute once on the complete visible current message, before inference."""
    body = active_text(body)
    # A reply's inherited subject can mention a resolved security event or an
    # obsolete cutoff. Only the current reply may establish that obligation.
    reply = bool(re.match(r'^\s*(?:re|fwd?|odg|одг|aw)\s*:', subject, re.I))
    clean = for_model(body)
    title = for_model(subject)
    lines = clauses(clean)
    # An explicit withdrawal supersedes preceding requests. Continue reading
    # for a replacement request, even on the same subject.
    withdrawn = [
        index
        for index, line in enumerate(lines)
        if WITHDRAWN.search(line) and not re.search(r'\b(?:if|unless|when)\b', line, re.I)
    ]
    active = lines[withdrawn[-1] + 1 :] if withdrawn else lines
    current = active + ([] if reply or withdrawn else clauses(title))
    text = '\n'.join(current)
    context = title + '\n' + text
    resolved = bool(RESOLVED.search(clean) or withdrawn)
    # A waiver in a different sentence may be specific to another action,
    # such as "you do not need to bring anything" after a required RSVP.
    optional = bool(
        re.search(
            r'\b(?:no (?:further |additional )?(?:action|reply|response|confirmation) (?:is )?'
            r'(?:required|needed|necessary)|no need to (?:reply|respond|confirm)|'
            r'(?:do not|don[’\']t) (?:reply|respond)|you (?:do not|don[’\']t) (?:have|need) to '
            r'(?:reply|respond|confirm)|nije potrebno (?:da )?(?:odgovor\w*|potvrd\w*))\b',
            serbian_latin(clean),
            re.I,
        )
    )
    voluntary = bool(
        re.search(
            r'\b(?:voluntary|(?:is |entirely )optional|optional survey|if interested|if you are interested)\b'
            r'|(?:^|[.!?\n])\s*optional[.!?]?\s*$',
            clean,
            re.I,
        )
    )
    promotion = bool(SALES.search(text) or re.search(r'\d+\s*%\s*(?:off|popust\w*|попуст\w*)\b', text, re.I))
    bulletin = bool(
        BULLETIN.search(text)
        or (
            bulk
            and re.search(
                r'\b(?:surveys?|voluntary|optional|weekly|bulletin|articles|top stories|live stream)\b',
                text,
                re.I,
            )
        )
    )
    unsubscribe_only = bool(
        bulletin
        and not bulk
        and not promotion
        and all(OPTIONAL_CTA.search(line) for line in current if BULLETIN.search(line))
    )
    receipt = bool(RECEIPT.search(text) or RECEIPT.search(serbian_latin(text)))
    parcel = bool(PARCEL.search(context))
    code = bool(
        CODE_CONTEXT.search(subject + '\n' + body)
        and (
            CODE_VALUE.search(body)
            or CODE_VALUE.search(subject)
            or CODE_CONTEXT.search(subject)
            and CODE_NOTICE.search(body)
            and not bulletin
        )
    )
    event, credential = account_signals('' if reply else title, lines, clean, code, bulletin)
    bill = billing_signals(current, text, context, received, now)
    demands = list(bill.demands)
    for index, line in enumerate(current):
        following = active[index + 1] if index + 1 < len(active) else ''
        if (
            bill.context or REQUEST_CONTEXT.search(line) or 'unless' in line.casefold()
        ) and SERVICE_WARNING.search(line):
            cutoff = cutoff_in(line, received, now)
            if cutoff:
                demands.append(Demand('cutoff', cutoff, cutoff[1] is None))
        # A separate current request can coexist with a settled payment.
        qualified = bool(REQUEST_CONTEXT.search(line) or (OBJECT.search(line) and not SALES.search(line)))
        if (resolved and line == title) or (optional and not qualified and not parcel):
            continue
        for request in request_in(line, title, received, now, bulk=bulk, parcel=parcel):
            if request.kind == 'payment' and bill.settled:
                continue
            if (
                voluntary
                and not REQUEST_CONTEXT.search(line)
                and not parcel
                and (not qualified or request.kind in ('reply', 'review'))
            ):
                continue
            if (promotion or bulletin) and not (qualified or parcel or unsubscribe_only):
                continue
            if (
                code
                and request.kind in ('confirm', 'update')
                and not request.deadline
                and not OBJECT.search(line)
            ):
                continue
            demands.append(with_following_date(request, following, received, now))
    # A promise by a third party sometimes looks like an instruction to
    # the model. A separate question to the recipient still deserves review.
    latin = serbian_latin(clean)
    informational = bool(
        (INFORMATIONAL.search(latin) or OTHER_PERSON.search(latin)) and not RECIPIENT_QUESTION.search(latin)
    )
    return Evidence(
        demands=tuple(dict.fromkeys(demands)),
        security=bool(event),
        account_event=event,
        credential_request=credential,
        code=code,
        paid=bill.paid,
        balance=bill.balance,
        automatic=bill.automatic,
        resolved=resolved,
        receipt=receipt,
        promotion=promotion,
        bulletin=bulletin,
        direct=bool(PERSONAL_NOTE.search(text)),
        bulk=bulk,
        failed_payment=bill.failed,
        waived=bill.waived,
        informational=informational,
    )
