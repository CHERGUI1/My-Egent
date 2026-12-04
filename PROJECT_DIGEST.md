# PROJECT DIGEST

آخر تحديث: 2026-12-04  
هذا الملف مرجع سريع للبنية والحالة، بحد أقصى 300 سطر. اقرأ `PROJECT_NOTES.md` أولاً؛ تُحدّث هذه الخلاصة عند طلب المستخدم.

## الهدف والمصدر

- J.A.R.V.I.S. مساعد شخصي صوتي محلي على Windows لمستخدم واحد.
- المصدر المعتمد: مستودع `jarvis-ai-assistant-main`، الفرع `v2`. مجلد `jarvis-v2` ليس مصدر التطوير.
- الصوت الحي عبر Gemini Live. الشات النصي والمهام المفوضة مساران منفصلان.
- المستخدم يتحدث بالفصحى/الدارجة مع الفرنسية والإنجليزية، ويذكر أن مفتاح الكلام Ctrl؛ يبدأ التشغيل من `start_jarvis.bat`. يفضل أداة مباشرة أو إذناً واضحاً أو مساراً ممنوحاً، وقراءة الملفات بلا استئذان، بلا حلقات موافقة.
- الثوابت: موافقة بشرية بالزر لتنفيذ الكود، حجب المسارات المحمية، سجل تدقيق محلي، وعدم اعتبار اجتياز الاختبارات بديلاً عن تجربة المستخدم الحية.

## خريطة المستودع

- `main.py`: بدء خدمة الصوت، استقبال الصوت/نصوصه، تنفيذ نداءات الأدوات، أحداث الصوت الاستباقية.
- `start_jarvis.bat` يبدأ `launcher.pyw` و`open_jarvis_dashboard.pyw` باستخدام `.venv`.
- `launcher.pyw` ينشئ عمليات منفصلة لـ`main.py`, `phone_dashboard.py`, `phone_live_bridge.py`, `jarvis_pet.pyw`، وقد يشغّل جسر WhatsApp عند توفره. يمرر `JARVIS_BG=1` ولا يقرأ `.env` مباشرة.
- `config.py` يقرأ `.env` عند الاستيراد (`override=False`) ويحدد أدوار النماذج؛ `main.py` يحمّل الإعدادات أيضاً، و`phone_dashboard.py` يحمّل `.env` في نقطة دخوله.
- `audio_manager.py`: PCM أحادي، إدخال 16 kHz وإخراج 24 kHz؛ إعدادات الميكروفون والكسب ومقاطعة الكلام.
- `ui_dashboard.py`: Cockpit في Tk ينطلق بخيط من `main.py`. `open_jarvis_dashboard.pyw` يفتح Overview عبر pywebview بعد انتظار خادم اللوحة.
- `phone_dashboard.py`: تهيئة خادم اللوحة ومجموعة أدواته ومجمع مفاتيح Gemini.
- `dashboard/routes.py`: endpoints للوحة؛ منها `/api/overview` و`/api/chat` وسجل المحادثة.
- `desktop_pc_next.html`: لوحة Overview وChat وSettings وتفاعلات الواجهة.
- `dashboard/ai_handler.py`: معالج الشات النصي، اختصار مخطط أدوات الشات، قياس الطلب والمحاولات، تنفيذ ردود الأدوات.
- `dashboard/gemini_pool.py`: `ClientPool` لتدوير مفاتيح Gemini، و`RequestLimiter`.
- `tools.py`: تعريفات الأدوات، تنفيذها، الموافقات، وسجل `work/jarvis-audit.jsonl`.
- `tools_files.py`: أدوات قراءة وكتابة وسرد وبحث الملفات.
- `folder_policy.py`: جذور المنح، Known Folders، المسارات المحمية، الطلبات المعلقة، قرارات الوصول وسجل الصلاحيات.
- `approval_endpoint.py`: واجهة موافقة محلية لطلبات تنفيذ الكود.
- `smart_runtime.py`: فحص وتشغيل الكود داخل بيئة محدودة؛ فحص مسار وتشغيل `sys.addaudithook` قرب السطر 418.
- `modules/core/task_orchestrator.py`: تنفيذ مهام `delegate_task` عبر Gemini/OpenRouter وأدوات محلية.
- `modules/core/routing_manager.py`: تصنيف المهام والأخطاء، تخطيط المسار، `QuotaManager` وحالة الحصص الدائمة.
- `modules/core/model_router.py`: فئات النماذج وإدارة اختيار النموذج.
- `modules/core/local_reminder.py`: إنشاء التذكيرات المحلية وربطها بطابور الصوت.
- `modules/core/live_vad.py`: اختيار VAD تلقائي أو PTT يدوي وإشارات بداية/نهاية الصوت.
- `modules/core/live_session_log.py`: يسجل نجاح الاتصال الصوتي الفعلي ووقت UTC والنموذج وإعدادات الصوت غير السرية إلى `work/live_voice_sessions.jsonl`.
- `modules/core/debug_audio.py`: تسجيل WAV ونص تشخيصي اختياري إلى `work/debug_audio/`، مع احتفاظ 10 مقاطع/24 ساعة.
- `conversation_history.py`: SQLite، المصدر والحالة، حفظ النص الجزئي، إغلاق الأدوار العالقة، والسجل القديم.
- `agent_core.py`: `TaskLedger` للأعمال والأحداث وحالاتها.
- `api_usage_tracker.py`: ملخص تراكمي لاستخدام مزودي/نماذج API، وليس تاريخاً مفصلاً لكل طلب.
- `model_activity.py`: حالة نموذج/مهمة نشطة واحدة قصيرة العمر، لا سجل تاريخي.
- `tests/`: اختبارات الأمان، التوجيه والحصص، المحادثة، الشات، الصوت، الإعدادات الذرية، والمهام.
- `work/`, `.env`, `.venv/`, `outputs/`, `scratch/`: بيانات تشغيلية/شخصية أو مؤقتة؛ مستثناة في `.gitignore`.

## أهم الدوال ونقاط الدخول

- `main.py:1282 main()` ثم `main.py:1107 run()` و`main.py:1057 run_session()`.
- `main.py:761 receive_responses()` يستقبل تفريغ إدخال المستخدم و`output_transcription`، ويحفظها في سجل المحادثة.
- `main.py:926 watch_proactive_events()` يدفع أحداث المؤقت/القرار إلى جلسة Live.
- `phone_dashboard.py:501 main()` يهيئ خادم اللوحة و`ClientPool` ومعالج الشات.
- `dashboard/routes.py:196 make_handler()` يبني معالج HTTP؛ `/api/overview` يبدأ قرب السطر 654 و`/api/chat` قرب 2444.
- `dashboard/ai_handler.py:197 run_phone_turn()` يجهز الأدوات والقياس؛ التنفيذ الأساسي في `_run_phone_turn_impl()` قرب 232.
- `modules/core/task_orchestrator.py:703 run_task()` مدخل المهام المفوضة؛ اختيار التصنيف والتوجيه قرب 129 و343.
- `modules/core/routing_manager.py:129 classify_task()`، `:204 classify_api_error()`، `:235 QuotaManager`، `:526 get_quota_manager()`.
- `tools.py:2703 resolve_decision()`، `:3848 execute_tool()`، وسجل الأدوات قرب `:237`.
- `folder_policy.py:247 _protected()`، `:288 list_grants()`، `:321 add_grant()`، `:355 authorize()`، و`:389 create_access_request()`.
- `tools_files.py:249 list_files()`، `:295 search_files()`، `:320 read_text_file()`، `:364 manage_file()`.
- `smart_runtime.py:182 _check_path()`، `:372 backup_before_write()` ضمن الحارس، `:418 sys.addaudithook`، `:503 run_task()`.
- `conversation_history.py:39 begin_turn()`، `:49 begin_event_turn()`، `:57 save_partial_response()`، `:66 finish_turn()`، `:76 reap_stale_turns()`، `:88 start_stale_turn_reaper()`.
- `agent_core.py:43 TaskLedger`.
- `modules/core/local_reminder.py:39 schedule_local_reminder()`.
- `modules/core/live_vad.py:10 is_manual_ptt_enabled()`، `:14 build_realtime_input_config()`، `:22 build_input_audio_transcription_config()`، `:29 send_utterance_start()`، `:36 send_utterance_end()`.
- `modules/core/live_session_log.py:10 log_live_session_connected()`.

## آخر 10 تغييرات مسجلة في Git

1. `ff10552` (2026-12-04): موافقة واحدة مقيدة بالهاش لدفعة `manage_file_batch`.
2. `d04b13e` (2026-12-03): إضافة ملخص بنية المشروع.
3. `b7e45ab` (2026-12-03): إضافة ملاحظات المشروع.
4. `9a55a80` (2026-12-03): تسجيل نص صوت المستخدم ووسائط النداء في audit، وتثبيت وقت إعادة تحميل الحصة.
5. `a10d4e5` (2026-12-03): إشارات VAD يدوية اختيارية عبر `JARVIS_PTT_MANUAL`.
6. `2c22fbc` (2026-12-03): مسجل WAV ونص تشخيصي اختياري عبر `JARVIS_DEBUG_AUDIO=1`.
7. `d786de6` (2026-12-02): تصنيف رفض الأمان والمسارات المحمية كـ `blocked` في audit.
8. `57df36e` (2026-12-02): مشاركة `QuotaManager` دائم بين معالج الشات ومنسق المهام.
9. `459e81f` (2026-12-02): عرض مؤقتات نشطة وحقل أمر سريع في Overview.
10. `58661d9` (2026-12-02): مزامنة حالة الموافقة في Overview وتنقية Live Mission وإظهار `quota_health`.

تغييرات سابقة لا تزال جزءاً من المصدر: `66ea2d4` قياس طلبات الشات وتقليص أدوات الشات العادي؛ `5bf1d8f` حفظ النص المنطوق للأحداث وإغلاق سجل المحادثة العالق.

## الحالة والتحقق

- الفرع عند إعداد هذا الملف: `v2`، وكان `git status` نظيفاً قبل تعديل ملفات التوثيق.
- آخر تشغيل كامل للاختبارات بتاريخ 2026-12-03: `93 passed, 1 warning in 40.80s`، مع loopback وصلاحية كتابة أوسع. التحذير من `audioop`.
- تحقق جلسة العمل 2026-12-04: اختبارا تلميح اللغة `2 passed` واختبار سجل الاتصال `1 passed`. المجموعة الكاملة لم تكتمل: اختبار الأمان اصطدم بـ`WinError 10013` ثم `WinError 10053`؛ تشغيل بقية الاختبارات أظهر إخفاقات وبقي معلقاً فأُوقف.
- التشغيل المقيد فشل عند جمع اختبار الأمان بسبب منع loopback (`WinError 10013`) ومنع كتابة ملف سياسة مؤقت (`WinError 5`).
- لم تُجرَ تجربة متصفح أو اختبار جلسة Gemini Live فعلية في جلسة إعداد هذا الملف.

## المسائل المفتوحة

- لا يرسل `dashboard/ai_handler.py` `thinking_config` أو `thinking_budget`، ولا يقرأ `usage_metadata.thoughts_token_count`؛ قياس التفكير غير متاح حالياً.
- مسجلة واقعة: تفريغ صوت طلب Valorant أصبح `reservas de carbono`، فاتبعت `delegate_task` ذلك النص، بينما قال الرد الصوتي إنه سيفتح Valorant. السجل السابق لا يحدد نموذج Live أو إعدادات الاتصال. أضيف للنموذج الأساسي تلميح لغات `ar-MA/fr-FR/en-US` وسجل اتصال فعلي؛ فاعلية التلميح ما زالت تحتاج تجربة حية.
- ادعى Jarvis مرة أنه لا يملك صلاحية إنشاء ملف على Desktop؛ لا يوجد دليل محفوظ يحدد سببها. ملاحظة: المستخدم يذكر Ctrl كمفتاح الكلام، بينما الافتراضي الحالي في `main.py` هو `capslock` ما لم يغيّره الإعداد.
- تقدير رموز طلبات الشات محلي تقريبي، لا `count_tokens` من Gemini.
- يجب التحقق الحي على جهاز المستخدم من تعديلات PTT والصوت التشخيصي وسجل الأحداث قبل إعلان استقرارها.
- `work/jarvis-audit.jsonl` قد يحتوي على نص صوتي ووسائط نداء عادية/مسارات؛ مفاتيح الاعتماد تُخفى بالاسم، لكن بيانات المستخدم ليست كلها أسرار اعتماد. راجعها كمعلومات خاصة محلية.
- لا تُعامل `api_usage_tracker.py` أو `model_activity.py` كسجل per-request: الأول تجميعي والثاني حالة نشطة فقط.
