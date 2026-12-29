# OpenRouter w Yolodesk

Presety `or-...` uruchamiają [Pi](https://github.com/earendil-works/pi) (runtime sesji `pi`) z modelem z OpenRoutera. Domyślnie jest `or-kimi` (`~moonshotai/kimi-latest`).

## Konfiguracja

Wszystko jest w zakładce VM: Accounts > OpenRouter. Klucz można też podać przy pierwszej konfiguracji: po zaznaczeniu OpenRouter kreator pyta o niego, gdy VM już działa, a GitHub jest połączony. Ten krok można pominąć.

- **Klucz API.** VM najpierw sprawdza go w OpenRouterze, a potem zapisuje w `~/.pi/agent/auth.json`. Klucz idzie do VM przez stdin, więc nie ma go w logach ani na liście procesów. Trafia też do kopii poświadczeń Yolodesk, z której wraca po resecie systemu. Agenci w VM mogą go odczytać, dlatego warto ustawić mu limit wydatków w OpenRouterze.
- **Budżet tygodniowy** w USD, domyślnie 10. AI usage pokazuje wydatki klucza w bieżącym tygodniu (od poniedziałku 00:00 UTC) jako procent budżetu. Po jego wyczerpaniu New session blokuje presety `or-...`, o ile jest inny wolny agent. Trwających sesji budżet nie zatrzymuje.
- **Presety.** Nazwa zawsze zaczyna się od `or-`; brakujący przedrostek jest dodawany. Podpowiedzi modeli pochodzą z Pi i obejmują to, co klucz może używać. Agent odświeża je raz dziennie i po zmianie klucza.

Presety i budżet są w `openrouter.json` obok `rules.json`.

Poza VM klucz dodaje się na hoście agenta poleceniem `pi auth login openrouter --api-key`.

## Sesje

Presety widać, gdy na hoście jest Pi, a OpenRouter przyjmuje klucz. Przed startem agent sprawdza, czy model jest na liście Pi: `--model` przyjmuje wzorce, więc Pi mogłoby zamiast brakującego modelu uruchomić podobny. Wznowiona sesja wraca do swojego ostatniego modelu, także po usunięciu presetu.

Zapytania do OpenRoutera idą bez limitu długości odpowiedzi: usuwa go [`pi_yolodesk_extension.js`](../../yolodesk-agent/pi_yolodesk_extension.js). Pi prosi o maksimum modelu, np. ok. 940 tys. tokenów dla Kimi, a OpenRouter odrzuca zapytanie błędem 402, gdy środki nie pokrywają całego limitu, nawet jeśli odpowiedź byłaby krótka. Bez limitu w zapytaniu rezerwuje mniej.

Zatwierdzanie przez AAP, katalog startowy i pliki sesji są takie jak dla [Maple](maple.md#zatwierdzanie-przez-aap).

## Instalacja na VM

Pi instaluje krok `pi` w `[[boot.steps]]`. Istniejąca VM z własnym `config.toml` go nie ma: trzeba go skopiować z `DEFAULT_CONFIG_TOML` w [`vm_builder.py`](../vm_builder.py) i zrestartować VM. Nie jest potrzebny, jeśli Pi zainstalował już starszy krok `maple`.

## Aktualizacja

Najpierw serwer Yolodesk, potem yolodesk-agent.
