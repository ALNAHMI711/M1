# دليل التشغيل المحلي والنشر على خادم (VPS / Oracle Cloud)

> الحالة: التداول الحقيقي LIVE مغلق برمجياً. المتاح: المحاكاة الورقية وSpot Testnet فقط.
> لا تضع أي سر في GitHub أو في ملفات المشروع. الأسرار تبقى في ملف `.env` غير مرفوع، وفي لوحة الإدارة.

## 1) المتطلبات
- Docker مع Docker Compose v2.
- لنشر عام: خادم Linux (Oracle Cloud Always Free أو أي VPS) واسم نطاق يشير إلى عنوانه، والمنفذان 80 و443 مفتوحان.
- لا تستخدم Render Free لبيانات التداول الدائمة: قرصه غير دائم.

## 2) إعداد الأسرار (محلياً وعلى الخادم)
التفاصيل الكاملة للتحقق والصلاحيات في `DEPLOYMENT_STAGING.md`. الخلاصة:
```bash
git clone https://github.com/ALNAHMI711/M1 && cd M1
umask 077 && cp .env.example .env && chmod 0600 .env
```
1. **مفتاح تشفير مفاتيح Testnet** (خارج المستودع، سطر Base64 واحد لـ32 بايت، بصلاحية 600 ومملوك لـ UID 10001):
   ```bash
   sudo mkdir -p /etc/m1 && sudo chmod 711 /etc/m1
   sudo sh -c 'umask 077; openssl rand -base64 32 > /etc/m1/testnet-encryption.key'
   sudo chown 10001:10001 /etc/m1/testnet-encryption.key && sudo chmod 600 /etc/m1/testnet-encryption.key
   ```
   ثم في `.env`: `M1_TESTNET_ENCRYPTION_KEY_FILE=/etc/m1/testnet-encryption.key`.
   يرفض M1 أي مفتاح بصلاحيات أوسع من 600، أو داخل مجلد المشروع، أو مملوك لغير root وUID 10001.
2. **مفتاح النسخ الاحتياطي** (مفتاح مستقل عن السابق، بالصيغة نفسها):
   ```bash
   sudo sh -c 'umask 077; openssl rand -base64 32 > /etc/m1/backup.key'
   sudo chown 10001:10001 /etc/m1/backup.key && sudo chmod 600 /etc/m1/backup.key
   sudo python3 -c 'import base64,pathlib;b=base64.b64decode(pathlib.Path("/etc/m1/backup.key").read_bytes().strip(),validate=True);assert len(b)==32;print("backup key format OK")'
   sudo stat -c '%a %u:%g %n' /etc/m1/backup.key   # المتوقع: 600 10001:10001
   ```
   ثم في `.env`: `M1_BACKUP_KEY_FILE=/etc/m1/backup.key`. **انسخ المفتاحين إلى مكان آمن خارج الخادم**: بدون مفتاح النسخ لا تُفتح النسخ الاحتياطية، وبدون مفتاح Testnet لا تُقرأ المفاتيح المحفوظة.
3. في `.env` أيضاً: `M1_AUTH_SECRET` (الناتج من `openssl rand -base64 48`)، `M1_SITE_ADDRESS` (اسم نطاق فقط بلا https://، وللتجربة المحلية `localhost`)، `M1_ADMIN_USERNAME`.
4. **تجزئة كلمة مرور المدير** (تُطلب مرتين، وتطبع التجزئة فقط):
   ```bash
   docker compose build backend
   docker compose run --rm --no-deps backend python -m app.auth hash-password
   ```
   الصق السطر الناتج في `M1_ADMIN_PASSWORD_HASH`. لا تحفظ كلمة المرور نفسها في أي ملف.
5. اترك `M1_TESTNET_ORDER_SUBMISSION_ENABLED` غير مضبوط حتى تقرر بنفسك بدء اختبار Testnet (انظر «تفعيل Testnet»). لا يوجد في M1 أي مسار لتفعيل LIVE.

## 3) التشغيل
الخدمات الثلاث (الأساسية، والمراقب، والنسخ الاحتياطي) تُركّب بملفات Compose:
```bash
docker compose -f compose.yaml -f compose.monitor.yaml -f compose.backup.yaml up -d --build
docker compose -f compose.yaml -f compose.monitor.yaml -f compose.backup.yaml ps   # يجب أن تكون كلها healthy
```
- بدون `compose.backup.yaml` لا توجد نسخ احتياطية، ويفشل التشغيل به إن لم يُضبط `M1_BACKUP_KEY_FILE`.
- بدون `compose.monitor.yaml` لا يعمل أي وقف خسارة أو هدف على Testnet ولا تنبيهات Telegram (انظر `PROTECTIVE_EXITS_AR.md`).
- افتح `https://<النطاق>/admin` (محلياً `https://localhost/admin`، وقد يطلب المتصفح قبول شهادة محلية). ادخل بحساب المدير، ثم أنشئ الحسابات الأخرى من تبويب «المستخدمون».
- إنشاء/إعادة تعيين مدير من سطر الأوامر: `docker compose exec backend python -m app.admin user <الاسم> --role ADMIN`.

### النشر على Oracle Cloud / VPS
1. أنشئ خادم Ubuntu، وافتح 80 و443 في قواعد الشبكة وفي جدار الخادم، ووجّه سجل DNS للنطاق إلى عنوانه. خطوات Oracle التفصيلية في `DEPLOYMENT_STAGING.md`.
2. ثبّت Docker، ونفّذ القسمين (2) و(3) على الخادم. Caddy يستخرج شهادة HTTPS تلقائياً.
3. لا تستخدم Render Free لبيانات التداول الدائمة (قرصه غير دائم).
4. النسخ الاحتياطي والاستعادة والنقل خارج الخادم: `BACKUP_RESTORE_AR.md`. نسخ `/backups` إلى خارج الخادم يدوي ولا يتم تلقائياً.

### تفعيل Testnet (قرار بشري، غير تلقائي)
Testnet لا يُفعَّل إلا إذا: أدخلتَ مفاتيح Testnet في `/admin/testnet`، ونجح اختبار الاتصال، وضبطتَ حدود المخاطر (لا قيم افتراضية)، وفعّلتَ الإعداد يدوياً، وضبطتَ `M1_TESTNET_ORDER_SUBMISSION_ENABLED=true` في `.env` وأعدتَ تشغيل `backend` و`monitor`. حفظ حدود المخاطر أو أي استعادة من نسخة احتياطية يعطّل Testnet مجدداً.

## 4) قائمة المفاتيح والإعدادات
| العنصر | أين يُدخل | ملاحظات |
|---|---|---|
| `M1_AUTH_SECRET` | `.env` | سر توقيع الجلسات |
| `M1_ADMIN_USERNAME` / `M1_ADMIN_PASSWORD_HASH` | `.env` | مدير البدء؛ تجزئة لا كلمة مرور |
| `M1_TESTNET_ENCRYPTION_KEY_FILE` | `.env` | مسار ملف مفتاح AES-256 (Base64، 600، خارج المستودع) |
| `M1_BACKUP_KEY_FILE` | `.env` | مسار مفتاح النسخ الاحتياطي (مطلوب مع `compose.backup.yaml`) |
| `M1_TRUSTED_PROXIES` | `.env` | مضبوط في Compose على شبكة الخدمة؛ لا تغيّره دون الحاجة |
| `M1_TESTNET_ORDER_SUBMISSION_ENABLED` | `.env` | يُترك غير مضبوط حتى تقرر بدء Testnet |
| `M1_MONITOR_INTERVAL_SECONDS` | `.env` | فترة المراقب (15 افتراضياً) |
| مفتاح وسر Binance Spot Testnet | `/admin/testnet` | مشفران، لا يظهران بعد الحفظ |
| حدود المخاطر (رأس المال، المخاطرة للصفقة، الخسارة اليومية، …) | `/admin/testnet` | لا قيم افتراضية؛ بدونها يُرفض التنفيذ |
| مزودو الذكاء الاصطناعي (عنوان، نموذج، مفتاح) | `/admin` ← الذكاء الاصطناعي | استشاري فقط |
| رمز بوت Telegram ومعرّف المحادثة | `/admin` ← الإعدادات | لتنبيهات الأخطاء ومفتاح الإيقاف |

## 5) ما لم يُختبر فعلياً
- لم يُجرَّب شيء ضد Binance Testnet الحقيقي ولا ضد مزودي AI أو Telegram حقيقيين (لا مفاتيح في بيئة التطوير)؛ الاختبارات تستخدم بدائل محاكية للنقل.
- لم يُجرَّب النشر على Oracle Cloud فعلياً؛ الدليل مبني على إعداد Compose الذي يُفحص في CI (فحص compose يبدأ الخدمات ويتحقق من صحتها، وليس على خادم حقيقي).
- أوامر هذا الدليل لم تُنفَّذ كلها حرفياً على خادم؛ نفّذها خطوة بخطوة وأبلغ عن أي اختلاف.
