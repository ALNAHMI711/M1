# تقرير التسليم (HANDOFF) — 9 ديسمبر 2026

> هذا الملف أحدث من `PROJECT_STATUS_AND_HANDOFF_AR.md` و`RELEASE_DELIVERY_AR.md` و`LOCAL_DEV.md` في ما يخص الفروع وطلبات الدمج.

## الحالة
- `main` عند `5f696b3` ولم يُدمج فيه شيء. LIVE ما زال محظوراً.
- لم يُرسل أي أمر إلى Binance (لا Testnet ولا Mainnet).

## طلبات الدمج المفتوحة (كلها مسودات، و7/7 فحوص ناجحة وقت كتابة التقرير)
| PR | الفرع | رأسه | المحتوى |
|---|---|---|---|
| #7 | `fix/dependency-audit-2026-12` | `5a62c92` | ثغرات certifi وopentelemetry-api |
| #6 | `fix/execution-adapter-result-validation` | `b3137e4` | رفض نتائج المحوّل المتناقضة (يتضمن #7) |
| #8 | `fix/testnet-recovery-credentials` | `534b57b` | الاستعادة بالمفاتيح المحفوظة |
| #9 | `fix/testnet-order-lifecycle` | `42ae441` | Idempotency وحالات الأمر |
| #10 | `feat/testnet-risk-engine` | `1d2db91` | محرك المخاطر على مسار Testnet |

**ترتيب الدمج:** #7 ثم #6 ثم #8 ثم #9 ثم #10. الطلبات #8 إلى #10 مبنية بعضها فوق بعض، فاستخدم "Create a merge commit" لا "Squash" لتجنب التعارضات.

## الاختبارات على رأس #10 (GitHub Actions)
- Backend: ‏486 ناجحاً.
- Frontend: ‏3342 ناجحاً في 55 ملفاً.
- المتصفح: 5 ناجحة. وفحوص Docker Compose والأمان وstaging preflight ناجحة.
- **لم يُنفذ:** تكامل حقيقي مع Binance Testnet.

## الإعدادات المطلوبة (القيم لا تُحفظ في Git)
- `M1_AUTH_SECRET` (32 بايت على الأقل)، `M1_ADMIN_USERNAME`، `M1_ADMIN_PASSWORD_HASH`
- `M1_SITE_ADDRESS`، `M1_TESTNET_ENCRYPTION_KEY_FILE` (ملف خارج المستودع، واحتفظ بنسخة منه)
- `M1_TESTNET_ORDER_SUBMISSION_ENABLED` (معطل افتراضياً)
- من صفحة `/admin/testnet`: مفاتيح Spot Testnet، ثم حدود المخاطر السبعة، ثم اختبار الاتصال، ثم التفعيل.

## ما لم يكتمل
1. **توحيد بوابات التنفيذ:** ما زالت `execution_boundary` و`execution_contract` و`execution_service` و`risk_gated_executor` موجودة بجانب `execution_policy`. مسار Spot Testnet يمر عبر `testnet_submission` ومعه `testnet_risk`، وPAPER له فحصه في `paper.py`.
2. **إغلاق الصفقات:** لا يوجد مسار بيع، فلا ربح أو خسارة محققة، والأوامر المنفذة تبقى محسوبة كصفقات مفتوحة.
3. **فرع `v0/production-execution-pipeline`:** لم تُراجع منه `risk_ledger` و`trade_plan` بعد.
4. **الأسواق:** Margin وUSD-M وCOIN-M وAlpha والأسهم غير مكتملة للتنفيذ.
5. **لوحة التحكم العربية الشاملة، وإدارة المستخدمين، ومزودو الذكاء الاصطناعي:** لم تُنفذ في هذه الجلسة.
6. **التشغيل:** النسخ الاحتياطي والاستعادة، وتدوير مفتاح التشفير، والمراقبة والتنبيهات، وإصلاح محدد المعدل خلف Caddy، ودليل VPS وOracle Cloud.
7. **تحديث الوثائق القديمة** المذكورة أعلاه.

## الخطوة التالية المحددة
1. مراجعة الطلبات ودمجها بالترتيب.
2. فرع `fix/proxy-aware-rate-limit`: الوثوق بعنوان Caddy الداخلي وحده في `http_safety.py` مع اختبارات تزوير الترويسة.
3. فرع `feat/ops-backup-restore`: سكربت نسخ SQLite متسق مع اختبار استعادة.
4. ثم توحيد بوابات التنفيذ، ثم مسار البيع على Testnet.
