# OpenRouter w Yolodesk

Presety `or-...` uruchamiają [Pi](https://github.com/earendil-works/pi) (runtime sesji `pi`) z modelem z OpenRoutera. Domyślnie jest `or-kimi` (`~moonshotai/kimi-latest`).

## Konfiguracja

OpenRouter włącza się w opcjach VM, w ramce Pi: w kreatorze pierwszej konfiguracji albo w zakładce VM. Karta Accounts > OpenRouter jest widoczna tylko wtedy, gdy jest zaznaczony. W kreatorze pojawia się, gdy VM już działa, a GitHub jest połączony; ten krok można pominąć.

Odznaczenie wyłącza od następnego startu VM presety `or-...`, recenzentów i wznawianie sesji na modelach OpenRoutera. Klucz, budżet i presety zostają. Krok startowy tworzy wtedy w VM plik `/run/yolodesk-openrouter-off`, który sprawdza agent; na hostach poza VM go nie ma, więc tam decyduje sam klucz. Jeśli klucz zapisano, zanim wybór zaczął działać, serwer raz zaznacza OpenRouter sam.

W karcie są:

- **Klucz API.** VM najpierw sprawdza go w OpenRouterze, a potem zapisuje w `~/.pi/agent/auth.json`. Klucz idzie do VM przez stdin, więc nie ma go w logach ani na liście procesów. Trafia też do kopii poświadczeń Yolodesk, z której wraca po resecie systemu. Agenci w VM mogą go odczytać, dlatego warto ustawić mu limit wydatków w OpenRouterze.
- **Budżet tygodniowy** w USD, domyślnie 10. AI usage pokazuje wydatki klucza w bieżącym tygodniu (od poniedziałku 00:00 UTC) jako procent budżetu. Po jego wyczerpaniu New session blokuje presety `or-...`, o ile jest inny wolny agent. Trwających sesji budżet nie zatrzymuje.
- **Presety.** Nazwa zawsze zaczyna się od `or-`; brakujący przedrostek jest dodawany. Podpowiedzi modeli pochodzą z Pi i obejmują to, co klucz może używać. Agent odświeża je raz dziennie i po zmianie klucza.

Presety i budżet są w `openrouter.json` obok `rules.json`.

Poza VM klucz dodaje się na hoście agenta poleceniem `pi auth login openrouter --api-key`.

## Sesje

Presety widać, gdy na hoście jest Pi, a OpenRouter jest włączony i przyjmuje klucz. Przed startem agent sprawdza, czy model jest na liście Pi: `--model` przyjmuje wzorce, więc Pi mogłoby zamiast brakującego modelu uruchomić podobny. Wznowiona sesja wraca do swojego ostatniego modelu, także po usunięciu presetu.

Zapytania do OpenRoutera idą bez limitu długości odpowiedzi: usuwa go [`pi_yolodesk_extension.js`](../../yolodesk-agent/pi_yolodesk_extension.js). Pi prosi o maksimum modelu, np. ok. 940 tys. tokenów dla Kimi, a OpenRouter odrzuca zapytanie błędem 402, gdy środki nie pokrywają całego limitu, nawet jeśli odpowiedź byłaby krótka. Bez limitu w zapytaniu rezerwuje mniej.

Zatwierdzanie przez AAP, katalog startowy i pliki sesji są takie jak dla [MiniCPM5](minicpm.md#zatwierdzanie-przez-aap).

## AI review

Gdy OpenRouter jest włączony i przyjmuje klucz, skrypty mogą recenzować także `or-gpt` (`openai/gpt-6.2-sol`), `or-claude` (`anthropic/claude-sonnet-5.6`) i `or-kimi` (`~moonshotai/kimi-latest`). Bez klucza nie są brane pod uwagę. Modele są stałe: `REVIEW_CANDIDATES` w [`yolodesk.py`](../yolodesk.py) i `OPENROUTER_MODELS` w [`review_python.py`](../../yolodesk-agent/review_python.py). Presety o tych samych nazwach dotyczą tylko sesji.

Każda recenzja jest płatna, więc ci recenzenci dostają dodatkowy punkt kary. Poza tym obowiązują ich zwykłe zasady: punkt powyżej 60% budżetu tygodniowego lub przy zbyt szybkim wydawaniu, 100 punktów powyżej 80%. W praktyce wchodzą, gdy subskrypcje są mocno zużyte, albo przy ponownej recenzji.

Recenzję wykonuje Pi bez narzędzi i bez zapisu sesji. [`pi_review_extension.js`](../../yolodesk-agent/pi_review_extension.js) usuwa limit odpowiedzi i ustawia `zdr` oraz `data_collection: "deny"`, więc skrypt nie trafia do dostawców, którzy przechowują dane lub na nich trenują. OpenRouter dopuszcza przy tym dostawców przechowujących dane tylko w celu wykrywania nadużyć, chyba że na koncie ustawiono „ZDR only”.

### Szacowany koszt recenzji

Szacunek, nie pomiar. Typowy skrypt: 2 tys. tokenów wejścia i 1 tys. wyjścia razem z rozumowaniem. Duży: 30 tys. i 2 tys. Ceny z OpenRoutera z 30.12.2026.

| Recenzent | Model | Cena za 1M tokenów (wej./wyj.) | Typowy skrypt | Duży skrypt | Płatność |
|---|---|---|---|---|---|
| `or-gpt` | GPT-6.2 Sol | $2 / $10 | $0,014 | $0,08 | budżet OpenRouter |
| `or-claude` | Claude Sonnet 5.6 | $2 / $10 | $0,014 | $0,08 | budżet OpenRouter |
| `or-kimi` | Kimi (najnowszy) | od $0,19 / $15,90 | od $0,016 | od $0,04 | budżet OpenRouter |
| `claude` | Claude Sonnet 5.5 przez agy | $2 / $10 | $0 (równowartość $0,014) | $0 (równowartość $0,08) | limit Antigravity |
| `gemini` | Gemini 4 Hydrogen przez agy | $1,50 / $7,50 | $0 (równowartość $0,011) | $0 (równowartość $0,06) | limit Antigravity |
| `claude-code` | Claude Sonnet | $2 / $10 | $0 (równowartość $0,014) | $0 (równowartość $0,08) | limit Claude Code |
| `codex` | GPT-6 Luna | nieznana | $0 | $0 | limit Codeksa |
| `copilot` | wybiera Copilot | nieznana | $0 | $0 | limit Copilota |

Równowartość to cena tych samych tokenów w OpenRouterze, bez instrukcji systemowych dodawanych przez CLI. Cena Kimi zależy od dostawcy, do którego trafi zapytanie. Budżet $10 wystarcza na ok. 600–700 typowych recenzji tygodniowo, o ile nie zużywają go sesje.

## Instalacja na VM

Pi instaluje krok `pi` z `BOOT_STEPS` w [`vm_builder.py`](../vm_builder.py), przy każdym starcie każdej VM.

## Aktualizacja

Najpierw serwer Yolodesk, potem yolodesk-agent. Wyjątkiem jest wersja, która dodaje recenzentów `or-...`: tu najpierw yolodesk-agent, bo starszy ich nie zna i recenzja kończy się błędem.
