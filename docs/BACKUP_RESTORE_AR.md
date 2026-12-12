# النسخ الاحتياطي والاستعادة

## التشغيل (مرة واحدة)
```bash
sudo mkdir -p /etc/m1
openssl rand -base64 32 | sudo tee /etc/m1/backup.key >/dev/null
sudo chown 10001:10001 /etc/m1/backup.key && sudo chmod 600 /etc/m1/backup.key
echo "M1_BACKUP_KEY_FILE=/etc/m1/backup.key" >> .env
docker compose -f compose.yaml -f compose.backup.yaml up -d
```
نسخة كل 24 ساعة (`M1_BACKUP_INTERVAL_SECONDS`) ويُحتفظ بآخر 14 (`M1_BACKUP_KEEP`). تظهر خدمة `backup` بحالة `unhealthy` إذا تأخرت النسخة.

## ما يجب حفظه خارج الخادم
1. ملفات النسخ `*.m1bk`.
2. مفتاح النسخ `backup.key`.
3. مفتاح تشفير مفاتيح Testnet (`M1_TESTNET_ENCRYPTION_KEY_FILE`). بدونه لا يمكن قراءة المفاتيح المحفوظة.

احفظ المفتاحين في مكان منفصل عن النسخ. النسخ على وحدة تخزين Docker في الخادم نفسه لا تحمي من فقدان الخادم، فانقلها دورياً:
```bash
docker compose -f compose.yaml -f compose.backup.yaml cp backup:/backups ./m1-backups-copy
```

## الاستعادة
```bash
dc="docker compose -f compose.yaml -f compose.backup.yaml"
$dc stop backend backup
# على خادم جديد: انسخ الملف أولاً إلى وحدة النسخ
$dc run --rm --no-deps backup python -m app.backup list
$dc run --rm --no-deps backup python -m app.backup restore /backups/<الملف> --force
$dc up -d
```
بعد الاستعادة يكون مفتاح الإيقاف مفعلاً، وTestnet معطلاً، وكل الجلسات ملغاة. السبب أن النسخة أقدم من الواقع. طابق الأوامر مع البورصة قبل إعادة التفعيل، فالأوامر المرسلة بعد وقت النسخة لن تظهر في السجل.
