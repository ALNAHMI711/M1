# دليل التشغيل المحلي والنشر على خادم (VPS / Oracle Cloud)

> الحالة: التداول الحقيقي LIVE مغلق برمجياً. المتاح: المحاكاة الورقية وSpot Testnet فقط.
> لا تضع أي سر في GitHub أو في ملفات المشروع. الأسرار تبقى في ملف `.env` غير مرفوع، وفي لوحة الإدارة.

## 1) المتطلبات
- Docker مع Docker Compose v2.
- لنشر عام: خادم Linux (Oracle Cloud Always Free أو أي VPS) واسم نطاق يشير إلى عنوانه، والمنفذان 80 و443 مفتوحان.
- لا تستخدم Render Free لبيانات التداول الدائمة: قرصه غير دائم.

## 2) تشغيل محلي
```bash
git clone https://github.com/ALNAHMI711/M1 && cd M1
git checkout <الفرع المراجَع>
umask 077
python3 -c "import secrets;print(secrets.token_urlsafe(48))"          # → M1_AUTH_SECRET
python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())" > ~/m1-master.key
```
أنشئ `.env` من `.env.example` وعبّئ: `M1_AUTH_SECRET`، `M1_ADMIN_USERNAME`، `M1_ADMIN_PASSWORD_HASH`،
`M1_TESTNET_ENCRYPTION_KEY_FILE` (المسار المطلق لـ `m1-master.key`)، و`M1_SITE_ADDRESS=localhost`.
توليد تجزئة كلمة المرور (داخل الحاوية، بدون إظهارها في السجل):
```bash
docker compose build backend
docker compose run --rm backend python -c "import getpass;from app.auth import password_hash;print(password_hash.hash(getpass.getpass()))"
```
ثم: `docker compose -f compose.yaml -f compose.monitor.yaml up -d --build` وافتح `https://localhost/admin`.

## 3) النشر على Oracle Cloud / VPS
1. أنشئ الخادم (Ubuntu)، افتح 80/443 في Security List وفي جدار الخادم، ووجّه سجل DNS للنطاق.
2. ثبّت Docker، وانسخ المشروع، وأنشئ `.env` كما في الأعلى مع `M1_SITE_ADDRESS=نطاقك` (اسم نطاق فقط بلا https://).
3. ضع ملف المفتاح الرئيسي خارج المستودع بصلاحيات `chmod 600`، واحفظ نسخة منه خارج الخادم: فقدانه يعني فقدان المفاتيح المشفرة.
4. شغّل: `docker compose -f compose.yaml -f compose.monitor.yaml -f compose.backup.yaml up -d --build`.
   Caddy يستخرج شهادة HTTPS تلقائياً. المراقب (`monitor`) يدير خطط TP/SL ويرسل التنبيهات.
5. ادخل `/admin` بحساب المدير ثم أنشئ حسابات أخرى من تبويب «المستخدمون».
6. النسخ الاحتياطي والاستعادة: `docs/BACKUP_RESTORE_AR.md`. انسخ ملفات `/backups` إلى مكان خارج الخادم بصورة دورية (لا يتم ذلك تلقائياً).

## 4) قائمة المفاتيح والإعدادات
| العنصر | أين يُدخل | ملاحظات |
|---|---|---|
| `M1_AUTH_SECRET` | `.env` | سر توقيع الجلسات |
| `M1_ADMIN_USERNAME` / `M1_ADMIN_PASSWORD_HASH` | `.env` | مدير البدء؛ تجزئة لا كلمة مرور |
| `M1_TESTNET_ENCRYPTION_KEY_FILE` | `.env` | ملف مفتاح AES-256 خارج المستودع |
| `M1_BACKUP_KEY_FILE` | `.env` | مفتاح تشفير النسخ الاحتياطية (اختياري) |
| `M1_TRUSTED_PROXIES` | `.env` | مضبوط افتراضياً على شبكة Compose |
| مفتاح وسر Binance Spot Testnet | `/admin/testnet` | مشفران، لا يظهران بعد الحفظ |
| حدود المخاطر (رأس المال، المخاطرة للصفقة، الخسارة اليومية، …) | `/admin/testnet` | لا قيم افتراضية؛ بدونها يُرفض التنفيذ |
| مزودو الذكاء الاصطناعي (عنوان، نموذج، مفتاح) | `/admin` ← الذكاء الاصطناعي | استشاري فقط |
| رمز بوت Telegram ومعرّف المحادثة | `/admin` ← الإعدادات | لتنبيهات الأخطاء ومفتاح الإيقاف |

## 5) ما لم يُختبر فعلياً
- لم يُجرَّب شيء ضد Binance Testnet الحقيقي ولا ضد مزودي AI أو Telegram حقيقيين (لا مفاتيح في بيئة التطوير)؛ الاختبارات تستخدم بدائل محاكية للنقل.
- لم يُجرَّب الإنتاج على Oracle Cloud فعلياً؛ الدليل مبني على إعداد Compose الذي يعمل في CI.
