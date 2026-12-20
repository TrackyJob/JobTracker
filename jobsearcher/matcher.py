"""Stage 1 rule-based prefilter. Cheap and broad; Sonnet (review.py) makes the fit call."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Config
from .extract import company_key, domain_of, to_usd

SENIOR = re.compile(r"\b(senior|sr\.?|snr)\b|\b(iii|iv)\b|\bl[5]\b", re.I)
STAFF = re.compile(r"\b(staff|principal|lead|distinguished|architect)\b|\bl[67]\b", re.I)
JUNIOR = re.compile(r"\b(junior|jr\.?|associate|entry[- ]level|graduate)\b|\b(engineer|developer|admin(istrator)?)\s+i\b|\bl[1-3]\b", re.I)
MID = re.compile(r"\b(ii|mid[- ]level|intermediate)\b|\bl4\b", re.I)

AWS_STRONG = re.compile(r"\b(aws|amazon web services|eks|ec2|cloudformation|aws cdk|fargate|route ?53|cloudwatch)\b", re.I)
AWS_WEAK = re.compile(r"\b(ecs|lambda|s3|iam|vpc|rds|dynamodb|sqs|sns|kinesis|aurora|elasticache|cdk)\b", re.I)
OTHER_CLOUD = re.compile(r"\b(azure|gcp|google cloud|oci|oracle cloud|alibaba cloud)\b", re.I)

# Remote locations naming only non-U.S. places (when nothing U.S.-ish is present).
# "america" alone is U.S.-ish ("North America", "Americas"), but not "Latin/South/Central America".
US_HINT = re.compile(
    r"\b(us|u\.s\.?|usa|united states|(?<!latin )(?<!south )(?<!central )america|americas|north america|anywhere|worldwide|global|"
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|hawaii|idaho|illinois|"
    r"indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|"
    r"montana|nebraska|nevada|new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|"
    r"oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|"
    r"west virginia|wisconsin|wyoming|puerto rico|district of columbia)\b",
    re.I,
)
# "Dublin, OH", "Paris, TX", "London, KY": a trailing U.S. state code outranks a foreign-sounding city.
# Case-sensitive on purpose: postings write state codes in capitals.
US_STATE_CODE = re.compile(
    r"(?:,|\s-)\s*(AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|"
    r"NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|PR)\b(?!\s*,?\s*(?:Canada|Mexico)\b)"
)
NON_US = re.compile(
    r"\b("
    # Americas (Latin America is never U.S.-eligible; Canada/Mexico only matter without a U.S. hint)
    r"canada|mexico|brazil|brasil|argentina|colombia|chile|peru|uruguay|paraguay|bolivia|ecuador|venezuela|"
    r"costa rica|guatemala|honduras|el salvador|nicaragua|dominican republic|jamaica|trinidad|bahamas|barbados|"
    r"latam|latin america|south america|central america|caribbean|"
    # Europe
    r"uk|united kingdom|great britain|england|scotland|wales|northern ireland|ireland|germany|deutschland|france|spain|"
    r"portugal|italy|netherlands|holland|belgium|luxembourg|switzerland|austria|poland|czech|czechia|slovakia|slovenia|"
    r"romania|bulgaria|hungary|greece|ukraine|serbia|croatia|bosnia|montenegro|albania|macedonia|moldova|belarus|"
    r"russia|estonia|latvia|lithuania|sweden|norway|denmark|finland|iceland|cyprus|malta|europe|emea|eu|dach|nordics|benelux|"
    # Middle East / Africa
    r"israel|turkey|t[uü]rkiye|egypt|morocco|tunisia|algeria|nigeria|ghana|kenya|ethiopia|uganda|tanzania|rwanda|"
    r"senegal|cameroon|zimbabwe|zambia|botswana|namibia|mozambique|south africa|africa|mena|uae|dubai|abu dhabi|saudi|"
    r"qatar|kuwait|bahrain|oman|lebanon|iran|iraq|"
    # Asia-Pacific
    r"india|pakistan|bangladesh|sri lanka|nepal|philippines|vietnam|thailand|cambodia|myanmar|malaysia|singapore|"
    r"indonesia|japan|korea|china|taiwan|hong kong|mongolia|kazakhstan|uzbekistan|armenia|azerbaijan|"
    r"australia|new zealand|apac|asia|anz|"
    # Canadian provinces
    r"ontario|quebec|qu[eé]bec|british columbia|alberta|manitoba|saskatchewan|nova scotia|new brunswick|"
    # cities that show up alone in locations
    r"berlin|munich|m[uü]nchen|hamburg|frankfurt|cologne|k[oö]ln|stuttgart|london|edinburgh|glasgow|belfast|"
    r"paris|lyon|madrid|barcelona|seville|lisbon|porto|amsterdam|rotterdam|brussels|zurich|z[uü]rich|geneva|"
    r"vienna|prague|budapest|belgrade|sofia|riga|vilnius|tallinn|stockholm|gothenburg|copenhagen|oslo|helsinki|"
    r"warsaw|krakow|krak[oó]w|wroclaw|wroc[lł]aw|bucharest|cluj|kyiv|kiev|lviv|dublin|cork|galway|milan|milano|istanbul|"
    r"tel aviv|tbilisi|yerevan|cairo|lagos|nairobi|accra|cape town|johannesburg|casablanca|"
    r"toronto|vancouver|montreal|montr[eé]al|ottawa|calgary|edmonton|winnipeg|"
    r"s[aã]o paulo|rio de janeiro|buenos aires|bogot[aá]|medell[ií]n|lima|quito|montevideo|guadalajara|monterrey|"
    r"bangalore|bengaluru|hyderabad|pune|chennai|mumbai|delhi|noida|gurgaon|gurugram|kolkata|ahmedabad|karachi|lahore|"
    r"dhaka|manila|cebu|jakarta|kuala lumpur|bangkok|ho chi minh|hanoi|seoul|tokyo|osaka|beijing|shanghai|shenzhen|"
    r"taipei|sydney|melbourne|brisbane|perth|adelaide|auckland|wellington"
    r")\b",
    re.I,
)
# Foreign city names that are also U.S. towns. Only these can be rescued by a state code:
# "Dublin, OH" is U.S., but "Madrid, MD, Spain" and "Bengaluru, IN" are not.
US_TWIN_CITIES = frozenset((
    "dublin", "paris", "london", "lima", "wellington", "ontario", "cairo", "melbourne", "warsaw",
    "delhi", "lebanon", "peru", "mexico", "geneva", "vienna", "milan", "milano", "new brunswick", "holland",
    "rotterdam", "amsterdam", "belfast", "glasgow", "bogota", "copenhagen", "cork", "quebec", "sydney", "manila",
))
# "Toronto, ON, CA" / "Vancouver, BC, CAN": CA here is Canada, not California.
CANADA_CODE = re.compile(r"(?:,|\s)\s*(ON|BC|QC|AB|MB|SK|NS|NB|NL|PE|YT|NT|NU)\s*,\s*(CA|CAN)\b")
# A posting that never says it is remote anywhere (location, title or description) is not a remote job.
REMOTE_MENTION = re.compile(
    r"\b(remote|remotely|work from (home|anywhere)|wfh|telecommut\w*|home[- ]based|anywhere in the (us|u\.s\.|united states|country)|"
    r"fully distributed|distributed (team|company|workforce)|location[- ](flexible|agnostic|independent)|virtual (role|position))\b",
    re.I,
)

# The posting says the work happens at a workplace (or near one). A job site's "remote" tag with
# none of this in the posting is taken at its word.
IN_PERSON = re.compile(
    r"\b(on-?site|in[- ]office|in[- ]person|hybrid|office[- ]based|"
    r"\d+\s*(?:-\s*\d+\s*)?days?\s+(?:a|per|each)\s+week\s+(?:in|at|from)\b|"
    r"(?:report|come|commute)\s+(?:in\s+)?to\s+(?:the|our|an?)\s+(?:\w+\s+){0,2}office|"
    r"within\s+(?:a\s+)?commut\w*\s+distance|commutable|"
    r"must\s+(?:live|reside|be\s+(?:located|based))\s+(?:in|within|near)|"
    r"local\s+candidates|relocation\s+(?:is\s+)?required|must\s+(?:be\s+(?:willing|able)\s+to\s+)?relocate)\b",
    re.I,
)


@dataclass
class Prefilter:
    role_match: bool
    level: str
    passes: bool                      # role_match and not excluded by remote/location/salary
    reasons: list[str] = field(default_factory=list)
    aws: int | None = None
    aws_terms: list[str] = field(default_factory=list)


def classify_level(title: str) -> str:
    if STAFF.search(title):
        return "staff"
    if SENIOR.search(title):
        return "senior"
    if JUNIOR.search(title):
        return "junior"
    if MID.search(title):
        return "mid"
    return "unspecified"


def title_matches(cfg: Config, title: str) -> bool:
    if not title:
        return False
    if not any(p.search(title) for p in cfg.title_include):
        return False
    return not any(p.search(title) for p in cfg.title_exclude)


def aws_signal(text: str | None) -> tuple[int | None, list[str]]:
    if not text:
        return None, []
    strong = {m.group(0).lower() for m in AWS_STRONG.finditer(text)}
    weak = {m.group(0).lower() for m in AWS_WEAK.finditer(text)}
    if strong:
        return 1, sorted(strong | weak)[:12]
    if OTHER_CLOUD.search(text):
        return 0, []
    return (1 if len(weak) >= 3 else 0), sorted(weak)[:12]


def us_eligible_location(location: str | None) -> bool:
    loc = location or ""
    if not loc.strip():
        return True
    if US_HINT.search(loc):          # e.g. "Remote - US", or multi-location lists that include the US
        return True
    if CANADA_CODE.search(loc):      # "Toronto, ON, CA"
        return False
    hits = {m.group(0).lower() for m in NON_US.finditer(loc)}
    if hits and hits <= US_TWIN_CITIES and US_STATE_CODE.search(loc):  # "Dublin, OH", "Paris, TX"
        return True
    if hits:                         # names only non-US places
        return False
    return True                      # bare "Remote", "Austin, TX", unknown -> let Sonnet judge


def _filter_rules(cfg: Config):
    rules = getattr(cfg, "_poster_rules", None)
    if rules is None:
        f = cfg.raw.get("filter", {})
        rules = ({company_key(n) for n in f.get("block_companies", []) if company_key(n)},
                 [re.compile(p, re.I) for p in f.get("block_company_patterns", [])],
                 [d.lower() for d in f.get("block_domains", [])])
        cfg._poster_rules = rules
    return rules


def blocked_poster(cfg: Config, company: str | None, links=(), learned=frozenset()) -> str | None:
    """Why this posting is a job-board relay rather than the employer's own listing (or None)."""
    names, patterns, domains = _filter_rules(cfg)
    ck = company_key(company)
    if ck and (ck in names or ck in learned):
        return f"job-board poster: {company}"
    if company and any(p.search(company) for p in patterns):
        return f"job-board poster: {company}"
    for link in links:
        host = domain_of(link) if link else None
        if host and any(d in host for d in domains):
            return f"links to another job board: {host}"
    return None


def prefilter(cfg: Config, title: str, location: str | None, remote: bool | None, workplace: str | None,
              description: str | None, salary_max: float | None, salary_cur: str | None,
              company: str | None = None, links=(), learned=frozenset()) -> Prefilter:
    m = cfg.match
    reasons: list[str] = []
    role = title_matches(cfg, title)
    level = classify_level(title)
    aws, terms = aws_signal(" ".join(x for x in (title, description) if x))
    if not role:
        return Prefilter(False, level, False, ["title"], aws, terms)
    why = blocked_poster(cfg, company, links, learned)
    if why:
        return Prefilter(True, level, False, [why], aws, terms)
    ok = True
    if m.get("require_remote", True):
        if remote is False or workplace in ("hybrid", "onsite"):
            ok = False
            reasons.append(f"not remote ({workplace or 'onsite'})")
        elif remote is None:
            if description and len(description) >= 300 and not REMOTE_MENTION.search(" ".join((title or "", location or "", description))):
                # the full posting is in and never mentions remote work: an office job with no flag set
                ok = False
                reasons.append("no remote mention in posting")
            else:
                reasons.append("remote unknown")
    if ok and m.get("us_only", True) and not us_eligible_location(location):
        ok = False
        reasons.append(f"non-US location: {location}")
    floor = float(m.get("salary_hard_floor_usd", 0) or 0)
    usd = to_usd(salary_max, salary_cur)
    if ok and floor and usd is not None and usd < floor:
        ok = False
        reasons.append(f"salary max ${usd:,.0f} < floor")
    return Prefilter(True, level, ok, reasons, aws, terms)


def rule_score(level: str, aws: int | None, salary_usd: float | None) -> float:
    s = {"senior": 3, "unspecified": 2.5, "mid": 2, "staff": 1.5, "junior": 1}.get(level, 1)
    s += 2 if aws == 1 else (0.5 if aws is None else 0)
    if salary_usd:
        s += min(salary_usd / 100000, 2.5)
    return round(s, 2)
