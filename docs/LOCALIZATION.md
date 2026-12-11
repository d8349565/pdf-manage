# 多语言维护

应用默认跟随系统显示语言，支持 `zh-CN`、`en`、`zh-TW`、`ja`、`ko`、`de`、`fr`、`es`。中文优先按 `Hans`（简体）或 `Hant`（繁体）字形选择，未指定字形时台湾、香港、澳门匹配繁体，其余中文匹配简体；其他语言先尝试系统的后续显示语言，均不支持时使用英语。

在“文件 → 应用设置 → 常规”选择界面语言并点击“保存并应用”，下次启动时生效。偏好项为 `interface/language`，默认值 `auto`；沿用安装版的用户配置或绿色版的 `Data/preferences.ini`。更换语言不关闭当前文档。界面语言与 OCR 识别能力分开，文字识别范围仍见 [OCR 说明](OCR.md)。安装器、已有资源管理器菜单、发布说明正文和操作指南截图仍保留原有语言。

## 修改界面文本

修改界面文案时，以中文原文为翻译键。把姓名、路径、PDF 正文、书签和批注作为占位符值传入，保留用户输入。

```python
from app.i18n import tr

label.setText(tr('已选 {p0} 页', p0=count))
```

需要保留原始值的元数据使用 `mark_text('OCR 组件')`，在显示处调用 `tr(title)`。跨语言稳定的命令 ID、设置键和状态码保留原值。译文请按目标语言组织完整句子。

## 同步与检查

在已有开发环境的仓库根目录执行：

```powershell
.venv\Scripts\python.exe packaging/sync_translations.py
```

此命令更新 `app/locales/source.json` 的源文本和代码位置，保留现有译文；缺项按语言输出到忽略入库的 `build/translations/<语言>.missing.json`。把待翻译项补入对应语言文件，不用重新翻译整个界面。源文本修改会表现为一个新增项和一个未使用的旧项，可据此调整旧译文；确认无其他入口使用后再删除旧项。

完成后执行：

```powershell
.venv\Scripts\python.exe packaging/sync_translations.py --check --require-complete
```

新增语言时，在 `app/i18n.py` 的 `LANGUAGES` 增加语言代码并填写对应的译文 JSON。构建从同一份语言目录选择 Qt 语言资源。

## README

GitHub 首页使用英文 `README.md`，简体中文位于 `README.zh-CN.md`，页首互相链接。安装、功能范围、限制、许可及重要入口变化时，两份文件在同一改动中同步。现有详细使用文档保留中文，在英文首页链接旁标明语言。
