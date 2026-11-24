"""
Bilingual Layout-Preserving Document Translation Subsystem for Vellakshya.
Provides:
- Domain-aware glossaries (Legal, Financial, Medical, Technical, General)
- High-performance SHA-256 Translation Memory caching
- Strict Local-First Privacy Gate (F13): deterministic offline translation with zero network egress
- Deterministic local translation only; model providers are disabled
- Segment-level layout alignment and typographic expansion factor calculations
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import unicodedata
from functools import lru_cache
from typing import Any, Optional

from app.ai.models import TranslatedSegment, TranslationRequest, TranslationResponse

logger = logging.getLogger(__name__)

# Supported language codes and labels
SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "English",
    "es": "Spanish (Español)",
    "fr": "French (Français)",
    "de": "German (Deutsch)",
    "hi": "Hindi (हिन्दी)",
    "te": "Telugu (తెలుగు)",
    "zh": "Chinese (中文)",
    "ja": "Japanese (日本語)",
    "pt": "Portuguese (Português)",
    "it": "Italian (Italiano)",
    "ar": "Arabic (العربية)",
    "ru": "Russian (Русский)",
}

# Domain Glossaries: English source key -> dict of target lang -> translated term
DOMAIN_GLOSSARIES: dict[str, dict[str, dict[str, str]]] = {
    "legal": {
        "force majeure": {
            "es": "fuerza mayor",
            "fr": "force majeure",
            "de": "höhere Gewalt",
            "hi": "अपरिहार्य घटना",
            "zh": "不可抗力",
            "ja": "不可抗力",
            "pt": "força maior",
            "it": "forza maggiore",
            "ar": "القوة القاهرة",
        },
        "indemnification": {
            "es": "indemnización",
            "fr": "indemnisation",
            "de": "Schadensersatz",
            "hi": "क्षतिपूर्ति",
            "zh": "赔偿",
            "ja": "免責補償",
            "pt": "indenização",
            "it": "indennizzo",
            "ar": "التعويض",
        },
        "severability": {
            "es": "divisibilidad",
            "fr": "divisibilité",
            "de": "Salvatorische Klausel",
            "hi": "पृथक्करणीयता",
            "zh": "可分割性",
            "ja": "可分性",
            "pt": "divisibilidade",
            "it": "separabilità",
            "ar": "قابلية الفصل",
        },
        "governing law": {
            "es": "ley aplicable",
            "fr": "loi applicable",
            "de": "anwendbares Recht",
            "hi": "लागू कानून",
            "zh": "管辖法律",
            "ja": "準拠法",
            "pt": "lei aplicável",
            "it": "legge applicabile",
            "ar": "القانون الواجب التطبيق",
        },
        "confidentiality": {
            "es": "confidencialidad",
            "fr": "confidentialité",
            "de": "Vertraulichkeit",
            "hi": "गोपनीयता",
            "zh": "保密性",
            "ja": "秘密保持",
            "pt": "confidencialidade",
            "it": "riservatezza",
            "ar": "السرية",
        },
        "breach of contract": {
            "es": "incumplimiento contractual",
            "fr": "rupture de contrat",
            "de": "Vertragsbruch",
            "hi": "अनुबंध का उल्लंघन",
            "zh": "违约",
            "ja": "契約違反",
            "pt": "violação contratual",
            "it": "violazione del contratto",
            "ar": "خرق العقد",
        },
        "limitation of liability": {
            "es": "limitación de responsabilidad",
            "fr": "limitation de responsabilité",
            "de": "Haftungsbeschränkung",
            "hi": "दायित्व की सीमा",
            "zh": "责任限制",
            "ja": "責任制限",
            "pt": "limitação de responsabilidade",
            "it": "limitazione di responsabilità",
            "ar": "تحديد المسؤولية",
        },
        "jurisdiction": {
            "es": "jurisdicción",
            "fr": "juridiction",
            "de": "Gerichtsstand",
            "hi": "न्यायाधिकार",
            "zh": "管辖权",
            "ja": "管轄裁判所",
            "pt": "jurisdição",
            "it": "giurisdizione",
            "ar": "الاختصاص القضائي",
        },
        "intellectual property": {
            "es": "propiedad intelectual",
            "fr": "propriété intellectuelle",
            "de": "geistiges Eigentum",
            "hi": "बौद्धिक संपदा",
            "zh": "知识产权",
            "ja": "知的財産",
            "pt": "propriedade intelectual",
            "it": "proprietà intellettuale",
            "ar": "الملكية الفكرية",
        },
        "termination": {
            "es": "terminación",
            "fr": "résiliation",
            "de": "Kündigung",
            "hi": "समाप्ति",
            "zh": "合同终止",
            "ja": "契約終了",
            "pt": "rescisão",
            "it": "risoluzione",
            "ar": "إنهاء",
        },
    },
    "financial": {
        "ebitda": {
            "es": "EBITDA (beneficio antes de intereses, impuestos, depreciaciones y amortizaciones)",
            "fr": "EBITDA",
            "de": "EBITDA",
            "hi": "ईबीआईटीडीए",
            "zh": "息税折旧摊销前利润 (EBITDA)",
            "ja": "EBITDA (償却前営業利益)",
            "pt": "EBITDA",
            "it": "EBITDA",
            "ar": "الأرباح قبل الفوائد والضرائب والإهلاك",
        },
        "balance sheet": {
            "es": "balance general",
            "fr": "bilan comptable",
            "de": "Bilanz",
            "hi": "तुलन पत्र (बैलेंस शीट)",
            "zh": "资产负债表",
            "ja": "貸借対照表",
            "pt": "balanço patrimonial",
            "it": "stato patrimoniale",
            "ar": "الميزانية العمومية",
        },
        "cash flow": {
            "es": "flujo de caja",
            "fr": "flux de trésorerie",
            "de": "Cashflow",
            "hi": "रोकड़ प्रवाह",
            "zh": "现金流",
            "ja": "キャッシュフロー",
            "pt": "fluxo de caixa",
            "it": "flusso di cassa",
            "ar": "التدفق النقدي",
        },
        "amortization": {
            "es": "amortización",
            "fr": "amortissement",
            "de": "Amortisation",
            "hi": "ऋणमुक्ति / ऋणपरिशोधन",
            "zh": "分期摊销",
            "ja": "償却",
            "pt": "amortização",
            "it": "ammortamento",
            "ar": "الإهلاك",
        },
        "depreciation": {
            "es": "depreciación",
            "fr": "dépréciation",
            "de": "Abschreibung",
            "hi": "मूल्यह्रास",
            "zh": "折旧",
            "ja": "減価償却",
            "pt": "depreciação",
            "it": "ammortamento beni materiali",
            "ar": "الإهلاك المتراكم",
        },
        "fiscal year": {
            "es": "año fiscal",
            "fr": "exercice financier",
            "de": "Geschäftsjahr",
            "hi": "वित्तीय वर्ष",
            "zh": "财政年度",
            "ja": "会計年度",
            "pt": "ano fiscal",
            "it": "anno fiscale",
            "ar": "السنة المالية",
        },
        "capital expenditure": {
            "es": "gasto de capital (CapEx)",
            "fr": "dépenses d'investissement",
            "de": "Investitionsausgaben (CapEx)",
            "hi": "पूंजीगत व्यय",
            "zh": "资本支出 (CapEx)",
            "ja": "設備投資 (CapEx)",
            "pt": "despesas de capital",
            "it": "spese in conto capitale",
            "ar": "النفقات الرأسمالية",
        },
        "gross profit": {
            "es": "beneficio bruto",
            "fr": "marge brute",
            "de": "Bruttogewinn",
            "hi": "सकल लाभ",
            "zh": "毛利润",
            "ja": "粗利益",
            "pt": "lucro bruto",
            "it": "utile lordo",
            "ar": "إجمالي الربح",
        },
        "accounts payable": {
            "es": "cuentas por pagar",
            "fr": "fournisseurs et comptes rattachés",
            "de": "Verbindlichkeiten aus Lieferungen und Leistungen",
            "hi": "देय खाते",
            "zh": "应付账款",
            "ja": "買掛金",
            "pt": "contas a pagar",
            "it": "debiti verso fornitori",
            "ar": "حسابات الموردين الدائنة",
        },
        "accounts receivable": {
            "es": "cuentas por cobrar",
            "fr": "clients et comptes rattachés",
            "de": "Forderungen aus Lieferungen und Leistungen",
            "hi": "प्राप्य खाते",
            "zh": "应收账款",
            "ja": "売掛金",
            "pt": "contas a receber",
            "it": "crediti verso clienti",
            "ar": "المدينون",
        },
    },
    "medical": {
        "clinical trial": {
            "es": "ensayo clínico",
            "fr": "essai clinique",
            "de": "klinische Studie",
            "hi": "नैदानिक परीक्षण",
            "zh": "临床试验",
            "ja": "治験・臨床試験",
            "pt": "ensaio clínico",
            "it": "studio clinico",
            "ar": "تجربة سريرية",
        },
        "informed consent": {
            "es": "consentimiento informado",
            "fr": "consentement éclairé",
            "de": "Einwilligung nach Aufklärung",
            "hi": "सचेत सहमति",
            "zh": "知情同意",
            "ja": "インフォームド・コンセント",
            "pt": "consentimento informado",
            "it": "consenso informato",
            "ar": "الموافقة المستنيرة",
        },
        "adverse event": {
            "es": "acontecimiento adverso",
            "fr": "événement indésirable",
            "de": "unerwünschtes Ereignis",
            "hi": "प्रतिकूल घटना",
            "zh": "不良事件",
            "ja": "有害事象",
            "pt": "evento adverso",
            "it": "evento avverso",
            "ar": "حدث ضار",
        },
        "double-blind": {
            "es": "doble ciego",
            "fr": "double aveugle",
            "de": "doppelblind",
            "hi": "डबल-ब्लाइंड",
            "zh": "双盲",
            "ja": "二重盲検",
            "pt": "duplo-cego",
            "it": "doppio cieco",
            "ar": "مزدوج التعمية",
        },
        "pharmacokinetics": {
            "es": "farmacocinética",
            "fr": "pharmacocinétique",
            "de": "Pharmakokinetik",
            "hi": "औषधगतिकी",
            "zh": "药物代谢动力学",
            "ja": "薬物動態学",
            "pt": "farmacocinética",
            "it": "farmacocinetica",
            "ar": "حركية الدواء",
        },
        "efficacy": {
            "es": "eficacia",
            "fr": "efficacité",
            "de": "Wirksamkeit",
            "hi": "प्रभावकारिता",
            "zh": "疗效",
            "ja": "有効性",
            "pt": "eficácia",
            "it": "efficacia",
            "ar": "الفعالية",
        },
        "placebo": {
            "es": "placebo",
            "fr": "placebo",
            "de": "Placebo",
            "hi": "प्लेसीबो",
            "zh": "安慰剂",
            "ja": "プラセボ",
            "pt": "placebo",
            "it": "placebo",
            "ar": "العلاج الوهمي",
        },
        "dosage": {
            "es": "posología / dosificación",
            "fr": "posologie",
            "de": "Dosierung",
            "hi": "मात्रा",
            "zh": "剂量",
            "ja": "用量",
            "pt": "dosagem",
            "it": "dosaggio",
            "ar": "الجرعة",
        },
        "contraindication": {
            "es": "contraindicación",
            "fr": "contre-indication",
            "de": "Kontraindikation",
            "hi": "मतभेद / वर्जना",
            "zh": "禁忌证",
            "ja": "禁忌",
            "pt": "contraindicação",
            "it": "controindicazione",
            "ar": "موانع الاستعمال",
        },
        "inclusion criteria": {
            "es": "criterios de inclusión",
            "fr": "critères d'inclusion",
            "de": "Einschlusskriterien",
            "hi": "समावेशन मानदंड",
            "zh": "入选标准",
            "ja": "選択基準",
            "pt": "critérios de inclusão",
            "it": "criteri di inclusione",
            "ar": "معايير الاشتمال",
        },
    },
    "technical": {
        "authentication": {
            "es": "autenticación",
            "fr": "authentification",
            "de": "Authentifizierung",
            "hi": "प्रमाणीकरण",
            "zh": "身份验证",
            "ja": "認証",
            "pt": "autenticação",
            "it": "autenticazione",
            "ar": "المصادقة",
        },
        "encryption": {
            "es": "cifrado",
            "fr": "chiffrement",
            "de": "Verschlüsselung",
            "hi": "एन्क्रिप्शन",
            "zh": "加密",
            "ja": "暗号化",
            "pt": "criptografia",
            "it": "crittografia",
            "ar": "التشفير",
        },
        "multi-tenant": {
            "es": "multi-inquilino (multi-tenant)",
            "fr": "multi-locataire",
            "de": "mandantenfähig",
            "hi": "मल्टी-टेनेंट",
            "zh": "多租户",
            "ja": "マルチテナント",
            "pt": "multilocatário",
            "it": "multi-tenant",
            "ar": "متعدد المستأجرين",
        },
        "scalability": {
            "es": "escalabilidad",
            "fr": "évolutivité",
            "de": "Skalierbarkeit",
            "hi": "स्केलेबिलिटी",
            "zh": "可扩展性",
            "ja": "スケーラビリティ",
            "pt": "escalabilidade",
            "it": "scalabilità",
            "ar": "قابلية التوسع",
        },
        "high availability": {
            "es": "alta disponibilidad",
            "fr": "haute disponibilité",
            "de": "hohe Verfügbarkeit",
            "hi": "उच्च उपलब्धता",
            "zh": "高可用性",
            "ja": "高可用性",
            "pt": "alta disponibilidade",
            "it": "alta disponibilità",
            "ar": "التوافر العالي",
        },
        "rate limiting": {
            "es": "limitación de frecuencia",
            "fr": "limitation du débit",
            "de": "Ratenbegrenzung",
            "hi": "दर सीमा",
            "zh": "速率限制",
            "ja": "レート制限",
            "pt": "limitação de taxa",
            "it": "limitazione delle richieste",
            "ar": "تحديد معدل الطلبات",
        },
        "api endpoint": {
            "es": "punto de conexión de la API",
            "fr": "point de terminaison de l'API",
            "de": "API-Endpunkt",
            "hi": "एपीआई समापन बिंदु",
            "zh": "API 端点",
            "ja": "APIエンドポイント",
            "pt": "ponto de extremidade da API",
            "it": "endpoint API",
            "ar": "نقطة نهاية واجهة برمجة التطبيقات",
        },
        "latency": {
            "es": "latencia",
            "fr": "latence",
            "de": "Latenz",
            "hi": "विलंबता",
            "zh": "延迟",
            "ja": "レイテンシ",
            "pt": "latência",
            "it": "latenza",
            "ar": "زمن الانتقال",
        },
        "data integrity": {
            "es": "integridad de los datos",
            "fr": "intégrité des données",
            "de": "Datenintegrität",
            "hi": "डेटा अखंडता",
            "zh": "数据完整性",
            "ja": "データ整合性",
            "pt": "integridade dos dados",
            "it": "integrità dei dati",
            "ar": "سلامة البيانات",
        },
        "microservices": {
            "es": "microservicios",
            "fr": "microservices",
            "de": "Microservices",
            "hi": "माइक्रोसर्विसेज",
            "zh": "微服务",
            "ja": "マイクロサービス",
            "pt": "microsserviços",
            "it": "microservizi",
            "ar": "الخدمات المصغرة",
        },
    },
    "general": {
        "executive summary": {
            "es": "Resumen ejecutivo",
            "fr": "Résumé exécutif",
            "de": "Zusammenfassung für Führungskräfte",
            "hi": "कार्यकारी सारांश",
            "zh": "执行摘要",
            "ja": "エグゼクティブサマリー",
            "pt": "Resumo executivo",
            "it": "Sintesi operativa",
            "ar": "الملخص التنفيذي",
            "te": "కార్యనిర్వాహక సారాంశం",
        },
        "introduction": {
            "es": "Introducción",
            "fr": "Introduction",
            "de": "Einleitung",
            "hi": "परिचय",
            "zh": "引言",
            "ja": "はじめに",
            "pt": "Introdução",
            "it": "Introduzione",
            "ar": "المقدمة",
            "te": "పరిచయం",
        },
        "conclusion": {
            "es": "Conclusión",
            "fr": "Conclusion",
            "de": "Fazit",
            "hi": "निष्कर्ष",
            "zh": "结论",
            "ja": "結論",
            "pt": "Conclusão",
            "it": "Conclusione",
            "ar": "الخاتمة",
            "te": "ముగింపు",
        },
        "recommendations": {
            "es": "Recomendaciones",
            "fr": "Recommandations",
            "de": "Handlungsempfehlungen",
            "hi": "सिफारिशें",
            "zh": "建议",
            "ja": "提言",
            "pt": "Recomendações",
            "it": "Raccomandazioni",
            "ar": "التوصيات",
            "te": "సిఫార్సులు",
        },
        "status": {
            "es": "Estado",
            "fr": "Statut",
            "de": "Status",
            "hi": "स्थिति",
            "zh": "状态",
            "ja": "ステータス",
            "pt": "Status",
            "it": "Stato",
            "ar": "الحالة",
            "te": "స్థితి",
        },
        "approved": {
            "es": "Aprobado",
            "fr": "Approuvé",
            "de": "Genehmigt",
            "hi": "स्वीकृत",
            "zh": "已批准",
            "ja": "承認済み",
            "pt": "Aprovado",
            "it": "Approvato",
            "ar": "معتمد",
            "te": "ఆమోదించబడింది",
        },
        "pending": {
            "es": "Pendiente",
            "fr": "En attente",
            "de": "Ausstehend",
            "hi": "लंबित",
            "zh": "待定",
            "ja": "保留中",
            "pt": "Pendente",
            "it": "In attesa",
            "ar": "معلق",
            "te": "పెండింగ్‌లో ఉంది",
        },
        "date": {
            "es": "Fecha",
            "fr": "Date",
            "de": "Datum",
            "hi": "दिनांक",
            "zh": "日期",
            "ja": "日付",
            "pt": "Data",
            "it": "Data",
            "ar": "التاريخ",
            "te": "తేదీ",
        },
        "page": {
            "es": "Página",
            "fr": "Page",
            "de": "Seite",
            "hi": "पृष्ठ",
            "zh": "页码",
            "ja": "ページ",
            "pt": "Página",
            "it": "Pagina",
            "ar": "الصفحة",
            "te": "పేజీ",
        },
    },
}

# Common phrase dictionary for offline deterministic translation
OFFLINE_PHRASE_MAPPINGS: dict[str, dict[str, str]] = {
    "action": {"hi": "कार्रवाई", "te": "చర్య"},
    "final review": {"hi": "अंतिम समीक्षा", "te": "తుది సమీక్ష"},
    "completion evidence": {"hi": "कार्य पूरा होने का प्रमाण", "te": "పని పూర్తయినట్లు ఆధారం"},
    "screen share": {"hi": "स्क्रीन साझा करना", "te": "స్క్రీన్ షేరింగ్"},
    "sample questions": {"hi": "नमूना प्रश्न", "te": "నమూనా ప్రశ్నలు"},
    "meeting minutes": {"hi": "बैठक का कार्यवृत्त", "te": "సమావేశపు కార్యవివరాలు"},
    "a test call works": {"hi": "परीक्षण कॉल सफल है", "te": "పరీక్ష కాల్ విజయవంతమైంది"},
    "a shared editor is readable": {
        "hi": "साझा किया गया एडिटर पढ़ने योग्य है",
        "te": "షేర్ చేసిన ఎడిటర్‌లోని వచనం చదవగలిగేలా ఉంది",
    },
    "answer aloud without reading, then check the answer": {
        "hi": "बिना पढ़े बोलकर जवाब दें, फिर अपना जवाब जाँचें",
        "te": "చదవకుండా బిగ్గరగా సమాధానం చెప్పండి, తర్వాత మీ సమాధానాన్ని సరిచూసుకోండి",
    },
    "annual compliance report": {
        "es": "Informe Anual de Cumplimiento",
        "fr": "Rapport Annuel de Conformité",
        "de": "Jährlicher Compliance-Bericht",
        "hi": "वार्षिक अनुपालन रिपोर्ट",
        "zh": "年度合规报告",
        "ja": "年次コンプライアンス報告書",
        "te": "వార్షిక అనుగుణత నివేదిక",
    },
    "key controls": {
        "es": "Controles Clave",
        "fr": "Contrôles Clés",
        "de": "Wesentliche Kontrollen",
        "hi": "प्रमुख नियंत्रण",
        "zh": "关键控制措施",
        "ja": "主要統制項目",
        "te": "ముఖ్య నియంత్రణలు",
    },
    "role-based access control with least privilege": {
        "es": "Control de acceso basado en roles con privilegio mínimo",
        "fr": "Contrôle d'accès basé sur les rôles avec moindre privilège",
        "de": "Rollenbasierte Zugriffskontrolle nach dem Minimalprinzip",
        "hi": "न्यूनतम विशेषाधिकार के साथ भूमिका-आधारित पहुँच नियंत्रण",
        "zh": "遵循最小权限原则的基于角色的访问控制",
        "ja": "最小権限の原則に基づくロールベースアクセス制御",
        "te": "కనిష్ఠ అధికారంతో పాత్ర-ఆధారిత ప్రాప్యత నియంత్రణ",
    },
    "end-to-end data encryption at rest and in transit": {
        "es": "Cifrado de datos de extremo a extremo en reposo y en tránsito",
        "fr": "Chiffrement des données de bout en bout au repos et en transit",
        "de": "Ende-zu-Ende-Datenverschlüsselung im Ruhezustand und bei der Übertragung",
        "hi": "विश्राम और पारगमन में एंड-टू-एंड डेटा एन्क्रिप्शन",
        "zh": "静态与传输中的端到端数据加密",
        "ja": "保存時および転送時のエンドツーエンドデータ暗号化",
        "te": "నిల్వలో మరియు ప్రసారంలో ఎండ్-టు-ఎండ్ డేటా గుప్తీకరణ",
    },
    "automated audit logging and tamper-evident signatures": {
        "es": "Registro de auditoría automatizado y firmas a prueba de manipulaciones",
        "fr": "Journalisation automatisée des audits et signatures inviolables",
        "de": "Automatisierte Audit-Protokollierung und manipulationssichere Signaturen",
        "hi": "स्वचालित ऑडिट लॉगिंग और छेड़छाड़-रोधी हस्ताक्षर",
        "zh": "自动化审计日志与防篡改签名",
        "ja": "自動監査ロギングと改ざん防止署名",
        "te": "స్వయంచాలక ఆడిట్ లాగింగ్ మరియు తారుమారు గుర్తించగల సంతకాలు",
    },
    "quarterly report": {
        "es": "Informe Trimestral",
        "fr": "Rapport Trimestriel",
        "de": "Quartalsbericht",
        "hi": "त्रैमासिक रिपोर्ट",
        "zh": "季度报告",
        "ja": "四半期報告書",
        "te": "త్రైమాసిక నివేదిక",
    },
    "financial performance": {
        "es": "Rendimiento Financiero",
        "fr": "Performance Financière",
        "de": "Finanzergebnis",
        "hi": "वित्तीय प्रदर्शन",
        "zh": "财务业绩",
        "ja": "財務業績",
        "te": "ఆర్థిక పనితీరు",
    },
    "operating revenue": {
        "es": "Ingresos Operativos",
        "fr": "Revenus d'Exploitation",
        "de": "Betriebsumsatz",
        "hi": "परिचालन राजस्व",
        "zh": "营业收入",
        "ja": "営業収益",
        "te": "నిర్వహణ ఆదాయం",
    },
    "action items and next steps": {
        "es": "Elementos de Acción y Próximos Pasos",
        "fr": "Actions à Mener et Prochaines Étapes",
        "de": "Aktionspunkte und nächste Schritte",
        "hi": "कार्य बिंदु और अगले कदम",
        "zh": "行动项与后续步骤",
        "ja": "アクションアイテムと今後の進め方",
        "te": "చర్య అంశాలు మరియు తదుపరి దశలు",
    },
}


class TranslationMemory:
    """In-memory and thread-safe translation memory cache keyed by SHA-256."""

    def __init__(self, max_size: int = 5000):
        if max_size < 1:
            raise ValueError("Translation memory max_size must be at least 1.")
        self._cache: dict[str, dict[str, Any]] = {}
        self._max_size = max_size
        self._lock = threading.RLock()

    def _make_key(self, source_lang: str, target_lang: str, domain: str, text: str) -> str:
        clean_text = text.strip()
        data = f"{source_lang.lower()}:{target_lang.lower()}:{domain.lower()}:{clean_text}"
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def get(
        self, source_lang: str, target_lang: str, domain: str, text: str
    ) -> Optional[dict[str, Any]]:
        key = self._make_key(source_lang, target_lang, domain, text)
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            entry["last_accessed"] = time.time()
            return dict(entry)

    def put(
        self,
        source_lang: str,
        target_lang: str,
        domain: str,
        source_text: str,
        target_text: str,
        provider: str,
        glossary_terms: list[str],
    ) -> None:
        key = self._make_key(source_lang, target_lang, domain, source_text)
        with self._lock:
            if key not in self._cache and len(self._cache) >= self._max_size:
                purge_count = max(1, int(self._max_size * 0.1))
                sorted_items = sorted(
                    self._cache.items(), key=lambda kv: kv[1].get("last_accessed", 0)
                )
                for oldest_key, _ in sorted_items[:purge_count]:
                    self._cache.pop(oldest_key, None)

            now = time.time()
            self._cache[key] = {
                "source_text": source_text,
                "target_text": target_text,
                "provider": provider,
                "glossary_terms": list(glossary_terms),
                "created_at": now,
                "last_accessed": now,
            }

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def size(self) -> int:
        with self._lock:
            return len(self._cache)


# Global singleton translation memory instance
_TRANSLATION_MEMORY = TranslationMemory()


def get_translation_memory() -> TranslationMemory:
    return _TRANSLATION_MEMORY


_LANGUAGE_CODE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")


def normalize_language_code(value: str, *, allow_auto: bool = False) -> str:
    """Normalize and validate an ISO/BCP-47-style language identifier."""
    normalized = (value or "").strip().lower().replace("_", "-")
    if allow_auto and normalized == "auto":
        return normalized
    if not _LANGUAGE_CODE_RE.fullmatch(normalized):
        raise ValueError(f"Invalid language code: {value!r}.")
    return normalized


def _base_language(code: str) -> str:
    return code.split("-", 1)[0]


def _sanitize_unicode_text(value: str) -> str:
    """Normalize Unicode while preserving script, combining marks, ZWJ, and bidi metadata."""
    if not isinstance(value, str):
        raise ValueError("Glossary input must be text.")
    normalized = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(
        char for char in normalized if char in {"\n", "\t"} or unicodedata.category(char) != "Cc"
    )


def split_text_into_segments(text: str) -> list[dict[str, Any]]:
    """
    Decomposes unstructured or semi-structured text into discrete semantic segments:
    headings, list items, table rows, and paragraphs.
    """
    lines = text.strip().split("\n")
    segments: list[dict[str, Any]] = []
    seg_idx = 0
    buffer: list[str] = []

    def flush_buffer() -> None:
        nonlocal seg_idx, buffer
        if buffer:
            joined = " ".join(buffer).strip()
            if joined:
                segments.append({"segment_id": seg_idx, "text": joined, "type": "paragraph"})
                seg_idx += 1
            buffer.clear()

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush_buffer()
            continue

        # Table row
        if stripped.startswith("|") and stripped.endswith("|"):
            flush_buffer()
            # Skip divider
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c).issubset({"-", ":", " "}) for c in cells if c):
                continue
            segments.append({"segment_id": seg_idx, "text": stripped, "type": "table_cell"})
            seg_idx += 1
            continue

        # Markdown or numbered heading
        if re.match(r"^#{1,6}\s", stripped) or re.match(r"^\d+\.\s+[A-Z]", stripped):
            flush_buffer()
            clean_h = re.sub(r"^#{1,6}\s", "", stripped)
            segments.append({"segment_id": seg_idx, "text": clean_h, "type": "heading"})
            seg_idx += 1
            continue

        # Standalone short Title line
        if (
            len(stripped) <= 60
            and not stripped.endswith((".", ";", ":", ","))
            and (
                stripped.istitle()
                or stripped.isupper()
                or re.match(r"^[A-Z][A-Za-z0-9\s\-_&/]+$", stripped)
            )
        ):
            flush_buffer()
            segments.append({"segment_id": seg_idx, "text": stripped, "type": "heading"})
            seg_idx += 1
            continue

        # Bullet or numbered item
        if re.match(r"^[-*•+]\s", stripped) or re.match(r"^\d+[\).]\s", stripped):
            flush_buffer()
            clean_item = re.sub(r"^[-*•+]\s", "", stripped)
            segments.append({"segment_id": seg_idx, "text": clean_item, "type": "list_item"})
            seg_idx += 1
            continue

        buffer.append(stripped)

    flush_buffer()
    return segments


_PAGE_REFERENCE_PATTERN = (
    r"(?:(?ai:use|see)|(?ai:refer)\s+(?ai:to))\s+(?ai:page)\s+(?P<page>[1-9][0-9]*)"
    r"(?P<page_suffix>\.\d+|,\s*\d+|\s*[-–—/]\s*\d+)?"
)
_DURATION_PATTERN = r"(?P<minutes>[0-9]+(?:[.,][0-9]+)?)\s+(?ai:minutes)"
_PAGE_REFERENCE_TEMPLATES = {"hi": "पृष्ठ {page} देखें", "te": "{page}వ పేజీ చూడండి"}
_DURATION_TEMPLATES = {"hi": "{minutes} मिनट", "te": "{minutes} నిమిషాలు"}


@lru_cache(maxsize=64)
def _compile_inline_matcher(
    target_lang: str, domain: str
) -> tuple[re.Pattern[str], dict[str, str]]:
    """Compile longest-first English terms while keeping Unicode text boundaries."""
    terms = {
        term: translations[target_lang]
        for glossary in (DOMAIN_GLOSSARIES["general"], DOMAIN_GLOSSARIES.get(domain, {}))
        for term, translations in glossary.items()
        if target_lang in translations
    }
    terms.update(
        (phrase, translations[target_lang])
        for phrase, translations in OFFLINE_PHRASE_MAPPINGS.items()
        if " " in phrase and target_lang in translations
    )
    # Scope ASCII case folding to the English terms so lookalikes cannot produce
    # dictionary keys that differ from the matched term. Keep PDF whitespace Unicode-aware.
    patterns = [
        r"\s+".join(rf"(?ai:{re.escape(word)})" for word in term.split())
        for term in sorted(terms, key=len, reverse=True)
    ]
    if target_lang in _PAGE_REFERENCE_TEMPLATES:
        patterns.insert(0, _PAGE_REFERENCE_PATTERN)
    if target_lang in _DURATION_TEMPLATES:
        patterns.insert(0, _DURATION_PATTERN)
    pattern = rf"\b(?:{'|'.join(patterns)})\b" if patterns else r"(?!)"
    return re.compile(pattern), terms


def translate_segment_deterministic(
    text: str,
    target_lang: str,
    domain: str = "general",
) -> tuple[str, list[str]]:
    """
    Offline deterministic translation engine with zero network egress (F13).
    1. Looks up exact matches in curated phrase mappings.
    2. Identifies and maps domain glossary terms.
    3. Translates dates, statuses, metrics, and connective tokens.
    """
    clean_lower = " ".join(text.lower().split())
    applied_terms: list[str] = []

    # 1. Exact phrase match
    if clean_lower in OFFLINE_PHRASE_MAPPINGS:
        mapping = OFFLINE_PHRASE_MAPPINGS[clean_lower]
        if target_lang in mapping:
            return mapping[target_lang], [text.strip()]

    # Match phrases and glossary terms against the original text in one pass.
    inline_matcher, terms = _compile_inline_matcher(target_lang, domain)

    def replace_match(match: re.Match[str]) -> str:
        captures = match.groupdict()
        if captures.get("page_suffix"):
            # Keep an ambiguous range or decimal reference intact.
            return match[0]
        term = " ".join(match[0].lower().split())
        applied_terms.append(term)
        if page := captures.get("page"):
            return _PAGE_REFERENCE_TEMPLATES[target_lang].format(page=page)
        if minutes := captures.get("minutes"):
            return _DURATION_TEMPLATES[target_lang].format(minutes=minutes)
        return terms[term]

    translated = inline_matcher.sub(replace_match, text)

    # 3. Common words / structural connectors if translating to Spanish (default test language)
    if target_lang == "es":
        word_map = {
            "overview": "descripción general",
            "report": "informe",
            "audit": "auditoría",
            "document": "documento",
            "verified": "verificado",
            "passed": "aprobado",
            "failed": "fallido",
            "controls": "controles",
            "total": "total",
            "summary": "resumen",
            "notes": "notas",
            "value": "valor",
            "description": "descripción",
        }
        for w, tr in word_map.items():
            pattern = re.compile(rf"\b{re.escape(w)}\b", re.IGNORECASE)
            translated = pattern.sub(tr, translated)

    return translated, list(dict.fromkeys(applied_terms))


def execute_document_translation(req: TranslationRequest) -> TranslationResponse:
    """
    Core translation orchestration pipeline:
    1. Extracts source text from request or transient document store.
    2. Segments into semantic units.
    3. Applies translation memory and deterministic local rules.
    4. Computes typographic expansion factor and font scaling recommendations.
    """
    if req.allow_external_ai:
        raise ValueError("AI translation is disabled by application policy.")

    t0 = time.time()
    raw_text = _sanitize_unicode_text(req.selected_text or "").strip()

    # If document_id provided without selected_text, read from transient store or chunks
    if not raw_text and req.document_id:
        import fitz

        from app.ai.router import _TRANSIENT_PDF_STORE

        item = _TRANSIENT_PDF_STORE.get(req.document_id)
        if item and item.get("bytes"):
            doc = fitz.open(stream=item["bytes"], filetype="pdf")
            if req.page_number and 1 <= req.page_number <= len(doc):
                raw_text = _sanitize_unicode_text(doc[req.page_number - 1].get_text())
            else:
                raw_text = _sanitize_unicode_text("\n\n".join(page.get_text() for page in doc))
            doc.close()

    if not raw_text:
        raise ValueError("No content is available for offline glossary processing.")

    requested_source = normalize_language_code(req.source_language, allow_auto=True)
    source_lang = "en" if requested_source == "auto" else requested_source
    target_lang = normalize_language_code(req.target_language)
    target_base = _base_language(target_lang)
    if target_base not in SUPPORTED_LANGUAGES:
        raise ValueError(
            f"No deterministic glossary pack is installed for target language {target_lang!r}."
        )
    domain = (req.domain or "general").strip().lower()
    if domain not in DOMAIN_GLOSSARIES:
        raise ValueError(f"Unknown glossary domain: {domain!r}.")

    segments_data = split_text_into_segments(raw_text)
    if not segments_data:
        segments_data = [{"segment_id": 0, "text": raw_text, "type": "paragraph"}]

    mem = get_translation_memory()
    translated_segments: list[TranslatedSegment] = []
    total_cache_hits = 0

    for seg in segments_data:
        s_id = seg["segment_id"]
        s_text = seg["text"]
        s_type = seg["type"]

        # Check translation memory cache first
        cached = mem.get(source_lang, target_base, domain, s_text)
        if cached:
            total_cache_hits += 1
            t_text = cached["target_text"]
            terms_applied = cached.get("glossary_terms", [])
            seg_provider = cached.get("provider", "memory_cache")
        else:
            t_text = None
            terms_applied = []
            seg_provider = "local_deterministic"

            t_text, terms_applied = translate_segment_deterministic(s_text, target_base, domain)
            seg_provider = "local_deterministic"

            # Record in translation memory
            mem.put(
                source_lang=source_lang,
                target_lang=target_base,
                domain=domain,
                source_text=s_text,
                target_text=t_text,
                provider=seg_provider,
                glossary_terms=terms_applied,
            )

        # Calculate typographic expansion factor
        src_len = max(1, len(s_text))
        tgt_len = len(t_text)
        expansion = tgt_len / src_len
        # Suggested scale: downscale if expansion > 1.0, bounded at 0.70 minimum
        suggested_scale = max(0.70, min(1.0, 1.0 / expansion if expansion > 1.0 else 1.0))

        changed = t_text != s_text
        translated_segments.append(
            TranslatedSegment(
                segment_id=s_id,
                source_text=s_text,
                target_text=t_text,
                segment_type=s_type,
                expansion_factor=round(expansion, 2),
                suggested_font_scale=round(suggested_scale, 2),
                glossary_terms_applied=terms_applied,
                changed=changed,
            )
        )

    full_translated_text = "\n\n".join(s.target_text for s in translated_segments)
    avg_expansion = (
        sum(s.expansion_factor for s in translated_segments) / len(translated_segments)
        if translated_segments
        else 1.0
    )

    if avg_expansion > 1.25:
        overflow_risk = "high"
    elif avg_expansion > 1.10:
        overflow_risk = "moderate"
    else:
        overflow_risk = "low"

    latency = round((time.time() - t0) * 1000, 2)
    changed_segments = sum(segment.changed for segment in translated_segments)
    unchanged_segments = len(translated_segments) - changed_segments
    coverage_percent = (
        round((changed_segments / len(translated_segments)) * 100, 2)
        if translated_segments
        else 0.0
    )

    return TranslationResponse(
        source_language=source_lang,
        source_language_name=SUPPORTED_LANGUAGES.get(
            _base_language(source_lang), source_lang.upper()
        ),
        target_language=target_base,
        target_language_name=SUPPORTED_LANGUAGES[target_base],
        domain=domain,
        original_text=raw_text,
        translated_text=full_translated_text,
        segments=translated_segments,
        total_segments=len(translated_segments),
        memory_cache_hits=total_cache_hits,
        provider="local_deterministic",
        operation="offline_glossary",
        changed_segments=changed_segments,
        unchanged_segments=unchanged_segments,
        coverage_percent=coverage_percent,
        complete_translation=False,
        average_expansion_factor=round(avg_expansion, 2),
        overflow_risk=overflow_risk,
        latency_ms=latency,
    )
