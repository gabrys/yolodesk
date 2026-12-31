# GitHub Copilot CLI w Yolodesk

Copilot CLI jest czwartym runtime’em sesji (`copilot`) i presetem agenta `copilot`. Wdrożony zakres: zatwierdzanie przez AAP, **New**, **Reopen**, **Close**, **Delete** oraz **Active/Closed** z podglądem. Miesięczny limit Copilota widać w **AI Usage**. [Komendy Copilot CLI](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference) · [Hooki Copilota](https://docs.github.com/en/copilot/reference/hooks-reference)

## Adapter zatwierdzeń AAP

`aap` nie obsługuje Copilota, więc hook `preToolUse` to własny skrypt, [`copilot_aap_hook.py`](../../yolodesk-agent/copilot_aap_hook.py). Tworzy zgłoszenie w API AAP z `context.runtime = "copilot"`, czeka na decyzję, a zgodę konsumuje przed uruchomieniem narzędzia. Copilot uruchamia narzędzie, gdy hook przekroczy limit czasu, dlatego hook ma `timeoutSec` dłuższy niż tydzień, a skrypt odmawia przy każdym błędzie. Gdy Yolodesk jest chwilowo niedostępny, skrypt ponawia żądania.

Nazwy narzędzi Copilota (`bash`, `view`, `create`, `edit`, `task`, `read_bash` i inne) są w [`TOOL_ALIASES`](../yolodesk_server/tools.py). `write_bash` wpisuje tekst do działającej powłoki, więc zostaje bez aliasu i zawsze czeka na decyzję.

## AI review

Hook dodaje do zgłoszenia `context.model`: model z wpisu `assistant.message` w `events.jsonl`, który zawiera to samo `toolCallId`. Przy `auto` model wybiera Copilot, więc tylko log go podaje. Gdy wpisu brakuje, hook bierze ostatni model sesji, a dla podagenta pomija model. Yolodesk dobiera dzięki temu recenzenta z innej rodziny modeli.

Copilot jest też rezerwowym recenzentem (`copilot` w `REVIEW_CANDIDATES`), uruchamianym z modelem `auto` i bez narzędzi. Kosztuje dodatkowy punkt, bo nie wiadomo z góry, jaki model oceni skrypt, a bez zmierzonego limitu nie jest używany. Sesja recenzji jest usuwana po zakończeniu. Najpierw trzeba zaktualizować yolodesk-agent, potem serwer: starszy agent nie zna tego recenzenta.

## Sesje

Sesje leżą w `~/.copilot/session-state/<uuid>/`. Czytnik bierze tytuł i `cwd` z `workspace.yaml`, a pierwszy prompt i aktywność z `events.jsonl`. Format tych plików nie jest udokumentowany, więc każde pole jest opcjonalne. Aktywną sesję rozpoznają otwarte pliki w katalogu sesji albo `--session-id` / `--resume` w linii poleceń. Nowe sesje dostają ID od Yolodesk (`--session-id`). Copilot nie ma polecenia usuwania, więc **Delete** usuwa katalog sesji.

## VM

Krok `copilot` z `BOOT_STEPS` w `vm_builder.py` instaluje `@github/copilot` z npm. Ustawienia domyślne włączają `storeTokenPlaintext` (w VM nie ma magazynu kluczy) i ufają `~` oraz `/tmp`. Copilot nie wymaga osobnej autoryzacji: po zalogowaniu gh w karcie VM i po każdym starcie VM Yolodesk przekazuje token GitHub CLI do `copilot login --with-token`, chyba że Copilot ma już ten token. Dlatego karta VM nie pokazuje Copilota w sekcji Accounts; błąd logowania trafia do logu VM, a próba powtarza się przy następnym starcie. Po `gh auth login` wykonanym ręcznie w terminalu VM Copilot dostanie nowy token przy następnym starcie VM. Token trafia do `~/.copilot/config.json`, który jest kopiowany do sejfu poświadczeń.

## Do potwierdzenia na zalogowanej instancji

- czy `events.jsonl` używa typów zdarzeń `user.message` i `assistant.turn_end`, od których zależą tytuł i aktywność;
- czy hook uruchamia się także w trybie `--allow-all`;
- pod jakim kluczem `config.json` trzyma token (sonda szuka wartości `gho_…`, `ghu_…`, `github_pat_…`).
