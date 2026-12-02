"""The main-complaint picker of the Consultation page.

A DDXPlus patient opens the consultation with one of 96 yes/no symptoms, the chief complaint (INITIAL_EVIDENCE in the
dataset). One list of all 96 is long and in no order that helps, so the picker offers them in two ways (picker()):

1. The most common: the COMMON complaints that the most patients of the DDXPlus validation split come with, as buttons
   above the rest. scripts/prepare_data.py counts them into data/processed/chief_complaints.json; without that file the
   demo patients are counted instead. The validation split is the one the knowledge base's statistics come from; the
   test split stays for the evaluation.
2. All of them by part of the body (GROUPS), each group most frequent first. A common complaint is listed in its group
   as well, as a second label of its button (a <label for> the same radio button), so that every complaint is one
   control and one value of the form.

The groups help the reader find a complaint; they take no part in the reasoning. They were assigned by hand from the
DDXPlus question of each complaint, by the part of the body or the kind of complaint a patient would name, and a test
checks that they hold every complaint exactly once. A filter box (static/js/app.js) matches the words typed against
the label, the DDXPlus question and a few everyday words in English and Bahasa Indonesia (TERMS), which is what a
visitor who does not know the clinical name would type.
"""
from __future__ import annotations

import json
import unicodedata
from collections import Counter
from functools import lru_cache

from ..paths import PROCESSED
from .views import complaint, phrase

COMMON = 12

GROUPS = (   # key, heading, the complaints of the group (evidence codes)
    ("body", "Whole body", "E_91 E_94 E_50 E_89 E_88 E_175 E_162 E_174 E_96 E_9 E_151"),
    ("pain", "Pain", "E_53 E_220 E_14 E_144 E_216 E_38 E_33"),
    ("breathing", "Breathing and cough",
     "E_66 E_201 E_45 E_77 E_214 E_194 E_203 E_166 E_112 E_202 E_67 E_64 E_23 E_75 E_128"),
    ("heart", "Heartbeat, dizziness and fainting", "E_155 E_164 E_76 E_82 E_159"),
    ("throat", "Nose, mouth and throat", "E_181 E_182 E_103 E_169 E_97 E_212 E_65 E_190 E_205 E_206 E_168"),
    ("gut", "Stomach and bowel", "E_148 E_211 E_210 E_51 E_179 E_140 E_188 E_150 E_30 E_173 E_161 E_32"),
    ("skin", "Skin and eyes", "E_129 E_92 E_154 E_178 E_127 E_170 E_74 E_52 E_172 E_180"),
    ("nerves", "Nerves and muscles", "E_43 E_176 E_156 E_83 E_63 E_84 E_90 E_157 E_177 E_93 E_192 E_193"),
    ("mind", "Mood and mind", "E_39 E_114 E_171 E_111"),
    ("periods", "Periods and vaginal discharge", "E_145 E_163"),
    ("timing", "Timing and triggers", "E_218 E_217 E_219 E_215 E_13 E_221 E_42"),
)

TERMS = {   # everyday words for a complaint, in English and Bahasa Indonesia, for the filter
    "E_53": "ache hurt sore chest pain headache stomach ache back pain sakit nyeri",
    "E_66": "breathless short of breath dyspnoea dyspnea sesak napas nafas",
    "E_201": "batuk",
    "E_181": "runny nose blocked nose stuffy nose cold flu pilek hidung tersumbat meler",
    "E_91": "temperature hot feverish demam panas",
    "E_129": "rash spots hives itchy skin ruam bintik gatal kulit",
    "E_151": "swollen oedema edema bengkak",
    "E_45": "haemoptysis hemoptysis blood in sputum batuk darah",
    "E_50": "sweat sweats night sweats keringat berkeringat",
    "E_77": "phlegm mucus dahak berdahak",
    "E_148": "sick queasy feel like vomiting mual",
    "E_89": "tired tiredness sleep lelah capek letih",
    "E_155": "racing heart pounding heart fast heartbeat berdebar jantung",
    "E_164": "arrhythmia jantung berdebar",
    "E_214": "whistling breath mengi",
    "E_194": "noisy breathing high-pitched mengorok",
    "E_218": "angina walking stairs effort exercise",
    "E_82": "dizzy lightheaded faint fainting pusing pingsan",
    "E_76": "dizzy lightheaded pusing",
    "E_159": "passed out blackout fainted pingsan",
    "E_97": "throat pain sakit tenggorokan radang",
    "E_220": "pleuritic chest pain breathing in nyeri dada",
    "E_14": "nyeri dada",
    "E_144": "aches myalgia body aches pegal nyeri otot",
    "E_175": "unwell flu malaise aches lemas",
    "E_217": "orthopnoea lying flat",
    "E_88": "exhausted bedridden lemas",
    "E_212": "hoarseness voice suara serak",
    "E_162": "losing weight berat badan turun",
    "E_51": "diarrhea loose stools runny stools diare mencret",
    "E_161": "not hungry nafsu makan",
    "E_32": "not hungry nafsu makan",
    "E_9": "glands swollen glands kelenjar",
    "E_103": "anosmia cannot smell penciuman",
    "E_140": "melaena melena tarry stools tinja hitam",
    "E_210": "haematemesis hematemesis muntah darah",
    "E_211": "vomiting throwing up throw up muntah",
    "E_166": "muntah batuk",
    "E_43": "fit fits convulsion epilepsy kejang",
    "E_176": "stroke paralysed paralyzed lumpuh",
    "E_157": "pins and needles kesemutan mati rasa",
    "E_177": "pins and needles kesemutan mati rasa",
    "E_93": "pins and needles kesemutan mati rasa",
    "E_52": "diplopia seeing double penglihatan ganda",
    "E_127": "tears tearing mata berair",
    "E_170": "mata gatal",
    "E_74": "red eye mata merah",
    "E_173": "heartburn reflux acid indigestion maag ulu hati",
    "E_30": "bloating swollen belly kembung perut",
    "E_65": "dysphagia sulit menelan",
    "E_182": "snot mucus ingus",
    "E_94": "shivering rigors menggigil",
    "E_178": "bruises bleeds memar perdarahan",
    "E_145": "menstruation heavy periods haid menstruasi",
    "E_163": "keputihan",
    "E_114": "mood swings irritability",
    "E_171": "unreal depersonalisation derealisation",
    "E_111": "fear panic takut",
    "E_39": "confusion disoriented bingung",
    "E_202": "pertussis batuk rejan",
    "E_23": "apnoea apnea snoring stops breathing",
    "E_38": "rahang",
    "E_206": "sariawan",
    "E_190": "drooling air liur",
    "E_42": "allergic allergy alergi",
    "E_154": "pallor pucat",
    "E_92": "flushing flush",
    "E_96": "berat badan naik",
}


def fold(text: str) -> str:
    """Lower case without accents, the form the filter compares: 'Guillain-Barré' -> 'guillain-barre'."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


@lru_cache(maxsize=1)
def _counted() -> tuple:
    path = PROCESSED / "chief_complaints.json"
    if not path.exists():
        return ()
    return tuple((r["evidence"], int(r["patients"])) for r in json.loads(path.read_text(encoding="utf-8")))


def frequencies(svc) -> tuple[dict, str]:
    """How many patients come with each complaint, and whose: the DDXPlus validation split, else the demo patients."""
    counted = dict(_counted())
    if counted:
        return counted, "validation"
    return dict(Counter(p.get("initial") for p in svc.patients)), "demo"


def picker(svc, selected: str | None) -> dict:
    """What the picker template (_complaints.html) needs: the common complaints, the groups, the complaint chosen,
    whether the full list starts open (when the chosen complaint is not a common one), and how many patients the
    common complaints account for."""
    freq, counted_on = frequencies(svc)
    by_code = {e.code: e for e in svc.complaints}
    order = sorted(by_code, key=lambda c: (-freq.get(c, 0), complaint(by_code[c].label).lower()))
    rank = {c: i for i, c in enumerate(order)}
    common = set(order[:COMMON])

    def item(code: str) -> dict:
        e = by_code[code]
        label = complaint(e.label)
        return {"code": code, "label": label, "question": e.question, "common": code in common,
                "find": fold(" ".join((label, e.question, TERMS.get(code, ""))))}

    groups, placed = [], set()
    for key, title, codes in GROUPS:
        codes = [c for c in codes.split() if c in by_code]
        placed.update(codes)
        groups.append({"key": key, "title": title, "items": [item(c) for c in sorted(codes, key=rank.get)]})
    rest = [c for c in order if c not in placed]     # a complaint no group holds (the test makes sure there is none)
    if rest:
        groups.append({"key": "other", "title": "Other", "items": [item(c) for c in rest]})
    total = sum(freq.values())
    chosen = selected if selected in by_code else None
    return {"common": [item(c) for c in order[:COMMON]], "groups": groups, "selected": chosen,
            "selected_label": phrase(complaint(by_code[chosen].label)) if chosen else "",
            "open": chosen is not None and chosen not in common, "count": len(by_code),
            "share": sum(freq.get(c, 0) for c in common) / total if total else None, "patients": total,
            "counted_on": counted_on}
