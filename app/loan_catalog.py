"""Indicative Bangladesh SME financing catalogue. EDIT THIS FILE when policies / rates change.

Every figure is an *indicative market reference*, not an offer. Verified from public news on 2026-12-02:
- Bangladesh Bank CMSME working-capital refinance fund (Tk 5,000 crore, launched June 2026): banks refinance at 4%,
  customer-level rate capped at 9%.            (Dhaka Tribune 08 Jun 2026; Ittefaq 09 Jun 2026)
- Other concessional CMSME schemes (e.g. FSFDMSME fund) at 7% via participating banks.   (Dhaka Tribune / bdnews24, May-Jun 2026)
- Market lending: average bank lending rate ~11.96% in April per Bangladesh Bank data; SME loans usually cost at least that.
                                               (Prothom Alo)
- Microfinance (MRA-regulated) lending is capped at 24% on declining balance (long-standing MRA rule - confirm current).
"""

AS_OF = "2026-12-02"
DISCLAIMER = {
    "en": "Indicative estimates for planning only - not a loan offer or financial advice. Rates, limits and eligibility are set by each bank and change often; confirm with the bank / Bangladesh Bank SME & Special Programmes Department.",
    "bn": "এগুলো শুধু পরিকল্পনার জন্য আনুমানিক হিসাব - ঋণের প্রস্তাব বা আর্থিক পরামর্শ নয়। সুদের হার, সীমা ও যোগ্যতা প্রতিটি ব্যাংক ঠিক করে এবং প্রায়ই বদলায়; ব্যাংক বা বাংলাদেশ ব্যাংকের এসএমই ও বিশেষ কর্মসূচি বিভাগ থেকে নিশ্চিত হয়ে নিন।",
}
SOURCES = [
    "https://www.dhakatribune.com/business/banks/412072/bb-unveils-5-000c-refinancing-fund-for-cmsmes",
    "https://en.ittefaq.com.bd/16875/bb-launches-tk-5-000cr-revolving-refinance-fund",
    "https://bdnews24.com/business/3c8a0526fe6e",
    "https://en.prothomalo.com/business/local/6dwhdipo7p",
]

DOCUMENTS = {
    "en": ["Valid trade license", "TIN certificate", "Owner NID (and guarantor NID if required)",
           "6-12 months of bank / mobile-wallet statements showing sales deposits", "Business premises proof (rent agreement or ownership)",
           "Collateral or guarantor papers if the bank requires them"],
    "bn": ["বৈধ ট্রেড লাইসেন্স", "টিআইএন সনদ", "মালিকের এনআইডি (প্রয়োজনে জামিনদারের এনআইডি)",
           "বিক্রির টাকা জমার ৬-১২ মাসের ব্যাংক বা মোবাইল ওয়ালেট স্টেটমেন্ট", "ব্যবসার ঠিকানার প্রমাণ (ভাড়ার চুক্তি বা মালিকানা)",
           "ব্যাংক চাইলে জামানত বা জামিনদারের কাগজ"],
}

# rateMin/rateMax in % p.a.; estimateRatePct & estimateTenureMonths are used ONLY to size the indicative range.
LOAN_OPTIONS = [
    {
        "id": "cmsme_wc_refinance", "ratePctMin": 4.0, "ratePctMax": 9.0, "estimateRatePct": 9.0, "estimateTenureMonths": 12,
        "minVerdict": "cautious", "maxPrincipalHint": None,
        "text": {
            "en": {"name": "CMSME working-capital refinance loan (Bangladesh Bank fund)", "provider": "Any participating scheduled bank",
                   "rate": "Up to 9% p.a. to the borrower (banks borrow from Bangladesh Bank at 4%)",
                   "tenure": "Working-capital limit; the sizing here assumes 12 months - confirm the exact tenure with the bank",
                   "suits": "Operating shops/small businesses that lack working capital (stock purchase, supplier payments)",
                   "caveat": "For existing operating CMSMEs; the bank decides eligibility and collateral. Cheapest option when eligible."},
            "bn": {"name": "সিএমএসএমই চলতি মূলধন রিফাইন্যান্স ঋণ (বাংলাদেশ ব্যাংক তহবিল)", "provider": "অংশগ্রহণকারী যেকোনো তফসিলি ব্যাংক",
                   "rate": "গ্রাহকের জন্য সর্বোচ্চ বার্ষিক ৯% (ব্যাংক বাংলাদেশ ব্যাংক থেকে ৪%-এ পায়)",
                   "tenure": "চলতি মূলধন সীমা; এখানকার হিসাবে ১২ মাস ধরা হয়েছে - সঠিক মেয়াদ ব্যাংক থেকে জেনে নিন",
                   "suits": "চলমান দোকান/ছোট ব্যবসা যাদের মালপত্র কেনা বা সরবরাহকারীর বিল মেটানোর মূলধন কম",
                   "caveat": "বিদ্যমান চলমান সিএমএসএমইর জন্য; যোগ্যতা ও জামানত ব্যাংক ঠিক করে। যোগ্য হলে এটাই সবচেয়ে সস্তা।"},
        },
    },
    {
        "id": "cmsme_concessional_7", "ratePctMin": 7.0, "ratePctMax": 7.0, "estimateRatePct": 7.0, "estimateTenureMonths": 24,
        "minVerdict": "cautious", "maxPrincipalHint": None,
        "text": {
            "en": {"name": "Concessional CMSME scheme loans (e.g. refinance schemes at 7%)", "provider": "Participating banks (scheme-specific)",
                   "rate": "About 7% p.a. under the schemes announced in 2026",
                   "tenure": "Scheme-specific; the sizing assumes 24 months",
                   "suits": "Eligible sectors/enterprises under each scheme (manufacturing, service, trading as defined by the scheme)",
                   "caveat": "Each scheme has its own eligibility, fund size and sector rules - ask your bank which schemes it participates in."},
            "bn": {"name": "রেয়াতি সিএমএসএমই স্কিমের ঋণ (যেমন ৭% রিফাইন্যান্স স্কিম)", "provider": "অংশগ্রহণকারী ব্যাংক (স্কিম অনুযায়ী)",
                   "rate": "২০২৬ সালে ঘোষিত স্কিমগুলোতে প্রায় বার্ষিক ৭%",
                   "tenure": "স্কিম অনুযায়ী; হিসাবে ২৪ মাস ধরা হয়েছে",
                   "suits": "প্রতিটি স্কিমের যোগ্য খাত/প্রতিষ্ঠান (স্কিমের সংজ্ঞা অনুযায়ী উৎপাদন, সেবা, ব্যবসা)",
                   "caveat": "প্রতিটি স্কিমের নিজস্ব যোগ্যতা, তহবিল ও খাতের নিয়ম আছে - আপনার ব্যাংক কোন স্কিমে আছে জিজ্ঞেস করুন।"},
        },
    },
    {
        "id": "bank_sme_loan", "ratePctMin": 12.0, "ratePctMax": 16.0, "estimateRatePct": 14.0, "estimateTenureMonths": 36,
        "minVerdict": "advisable", "maxPrincipalHint": None,
        "text": {
            "en": {"name": "Commercial bank SME working-capital / term loan", "provider": "Private & state commercial banks, SME-focused banks",
                   "rate": "Roughly 12-16% p.a. (indicative: the average bank lending rate was ~12% in April 2026 and SME loans usually cost at least that)",
                   "tenure": "Working capital: 12 months, renewable. Term loan: 24-60 months (sizing assumes 36)",
                   "suits": "Expansion, equipment, larger stock purchases when profit comfortably covers the instalment",
                   "caveat": "Collateral or personal guarantee is common. Only take it if projected profit stays positive - instalments are due even in slow months."},
            "bn": {"name": "বাণিজ্যিক ব্যাংকের এসএমই চলতি মূলধন / মেয়াদি ঋণ", "provider": "বেসরকারি ও সরকারি বাণিজ্যিক ব্যাংক, এসএমই-কেন্দ্রিক ব্যাংক",
                   "rate": "মোটামুটি বার্ষিক ১২-১৬% (আনুমানিক: ২০২৬ সালের এপ্রিলে ব্যাংকের গড় ঋণের সুদ ছিল ~১২%, এসএমই ঋণ সাধারণত এর কম নয়)",
                   "tenure": "চলতি মূলধন: ১২ মাস, নবায়নযোগ্য। মেয়াদি ঋণ: ২৪-৬০ মাস (হিসাবে ৩৬ ধরা হয়েছে)",
                   "suits": "ব্যবসা সম্প্রসারণ, যন্ত্রপাতি, বড় মালের কেনাকাটা - যখন লাভ দিয়ে কিস্তি স্বচ্ছন্দে মেটে",
                   "caveat": "জামানত বা ব্যক্তিগত গ্যারান্টি সাধারণত লাগে। প্রক্ষেপিত লাভ ইতিবাচক থাকলেই নিন - মন্দা মাসেও কিস্তি দিতে হয়।"},
        },
    },
    {
        "id": "mfi_micro_loan", "ratePctMin": 18.0, "ratePctMax": 24.0, "estimateRatePct": 24.0, "estimateTenureMonths": 12,
        "minVerdict": "cautious", "maxPrincipalHint": 500000,
        "text": {
            "en": {"name": "Microfinance (MFI / NGO) loan - small amounts only", "provider": "MRA-licensed MFIs/NGOs",
                   "rate": "Up to about 24% p.a. on declining balance (regulatory ceiling) - expensive",
                   "tenure": "Usually 6-12 months with weekly/monthly instalments (sizing assumes 12)",
                   "suits": "Only small, short-term working-capital gaps when cheaper bank options are not available",
                   "caveat": "Costly; use as a last resort, never to cover running losses."},
            "bn": {"name": "ক্ষুদ্রঋণ (এমএফআই / এনজিও) - শুধু ছোট অঙ্ক", "provider": "এমআরএ-লাইসেন্সপ্রাপ্ত এমএফআই/এনজিও",
                   "rate": "ক্রমহ্রাসমান স্থিতিতে প্রায় ২৪% পর্যন্ত (নিয়ন্ত্রক সীমা) - ব্যয়বহুল",
                   "tenure": "সাধারণত ৬-১২ মাস, সাপ্তাহিক/মাসিক কিস্তি (হিসাবে ১২ ধরা হয়েছে)",
                   "suits": "সস্তা ব্যাংক ঋণ না পেলে শুধু ছোট ও স্বল্পমেয়াদি মূলধনের ঘাটতিতে",
                   "caveat": "খরচ বেশি; শেষ উপায় হিসেবে নিন, চলমান লোকসান ঢাকতে কখনোই নয়।"},
        },
    },
]
