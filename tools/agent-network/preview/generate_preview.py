"""Create a local, entirely synthetic preview using the actual extension UI."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXTENSION = ROOT.parent / "extension"
GENERATED = ROOT / "generated"


def generate():
    GENERATED.mkdir(exist_ok=True)
    (GENERATED / "c").mkdir(exist_ok=True)
    for filename in ("popup.html", "sidepanel.html", "queue.html"):
        markup = (EXTENSION / filename).read_text()
        markup = markup.replace("<head>", '<head>\n<base href="../../extension/">', 1)
        markup = markup.replace("<script src=", '<script src="../preview/fixture.js"></script>\n<script src=', 1)
        markup = markup.replace('href="queue.html"', 'href="../preview/generated/queue.html"')
        (GENERATED / filename).write_text(markup)
    (GENERATED / "c" / "hud.html").write_text("""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><base href="../../../extension/">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HUD · synthetic preview</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#1b1b1c;color:#e8e8e8;font:15px/1.65 system-ui}
nav{height:100vh;position:fixed;left:0;top:0;width:215px;background:#141415;padding:20px}
nav p{font-size:13px;color:#a4a4a8}main{margin-left:215px;padding:45px 36px;max-width:900px}
article{margin:24px 0}h1{font-size:23px}header{display:flex;justify-content:space-between}
.example{border:1px solid #3c3c40;background:#252527;border-radius:12px;padding:16px}
.composer{margin-top:60px;background:#303033;border-radius:22px;padding:15px;color:#b0b0b7}
button{font:inherit}#show-preview{background:#343439;color:white;border:1px solid #777;border-radius:8px;padding:6px 12px}
@media(max-width:700px){nav{display:none}main{margin-left:0;padding:20px}}
</style></head><body>
<nav><strong>ChatGPT · макет</strong><p>Новый чат</p><p>Поиск чатов</p><p>Проект Agent Network</p><p>Runtime migration</p><p>UI/UX V2</p></nav>
<main><header><h1>Agent Network UI/UX V2</h1><button id="show-preview">Показать HUD</button></header>
<p class="example">Это локальный демонстрационный чат. Ни один настоящий агент не подключён. Данные, задачи и сообщения вымышлены.</p>
<article><strong>Пользователь</strong><p>Проверь реализацию и результаты тестирования.</p></article>
<article><strong>Ассистент</strong><p>Рабочая ветка подготовлена. Проверяю регрессии, интерфейс и поведение в небольшом окне.</p><p>Плавающая панель справа использует тот же код, который входит в расширение.</p></article>
<div class="composer">Демонстрационный редактор (не отправляет сообщения)</div></main>
<script src="../preview/fixture.js"></script><script src="agent-status.js"></script><script src="ui-theme.js"></script><script src="agent-hud.js"></script><script src="../preview/hud-preview.js"></script>
</body></html>""")
    (GENERATED / "index.html").write_text("""<!doctype html><html lang="ru">
<head><meta charset="utf-8"><title>Agent Network UI/UX V2</title><style>
body{font:15px/1.6 system-ui;background:#111722;color:#eaf1fa;max-width:800px;margin:50px auto;padding:20px}
a{display:block;color:#78e0cb;background:#192332;border:1px solid #38495d;border-radius:10px;padding:14px;margin:10px 0;text-decoration:none}
small{color:#a9bbce}
</style></head><body><h1>Agent Network UI/UX V2</h1>
<p>Локальный интерактивный просмотр реального интерфейса на синтетических данных. Не подключается к серверу, не отправляет сообщения и не использует токены.</p>
<a href="popup.html" target="_blank">Popup · быстрые действия и настройки</a>
<a href="c/hud.html" target="_blank">Floating HUD · вкладки, resize, dock, тема и виджеты</a>
<a href="sidepanel.html" target="_blank">Side Panel · агенты, переписки, Jobs и задачи</a>
<small>Ctrl+K внутри интерфейсов открывает команды. Это демонстрация содержимого Side Panel; нативное открытие панели доступно при загрузке расширения.</small></body></html>""")


if __name__ == "__main__":
    generate()
    print(GENERATED / "index.html")
