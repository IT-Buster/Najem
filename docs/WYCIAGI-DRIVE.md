# Wyciągi CSV z Google Drive (folder „Wyciagi”)

Przycisk **Opłaty → Sprawdź przelewy** czyta potwierdzenia przelewów z Gmaila oraz — jeśli skonfigurowano —
nowe lub zmienione pliki **CSV** z folderu *Wyciagi* na Google Drive (historia rachunku VeloBank / mBank).
Każdy plik jest wczytywany raz (tabela `wyciagi_pliki`; po zmianie pliku — ponownie). PDF-y są pomijane
(wyciągi PDF banków są zaszyfrowane). Z pliku zapisywane są tylko przelewy za opłaty.

Dostęp: zdalny dysk rclone `wyciagi:` (zmienna `NAJEM_WYCIAGI`), tylko do odczytu, wskazujący sam folder.
Zalecane jest **konto usługi** Google — widzi wyłącznie folder, który mu udostępnisz, i nie wymaga logowania
w przeglądarce na serwerze.

1. https://console.cloud.google.com → nowy projekt (np. „asystent-najmu”).
2. *Interfejsy API i usługi → Biblioteka* → **Google Drive API** → Włącz.
3. *Administracja → Konta usługi* → Utwórz konto usługi (np. `wyciagi`), bez ról.
   W koncie: *Klucze → Dodaj klucz → JSON* — pobierze się plik `.json`.
4. Na Google Drive: folder **Wyciagi** → Udostępnij → adres konta usługi
   (`wyciagi@<projekt>.iam.gserviceaccount.com`) → **Przeglądający**.
5. Plik klucza na serwer (tylko dla właściciela):
   `/mnt/nvme/docker/najem/asystentnajmu-dane/drive-wyciagi.json`, `chmod 600`.
6. Zdalny dysk rclone (w kontenerze aplikacji):

       /workspace/bin/rclone config create wyciagi drive scope=drive.readonly \
         service_account_file=/workspace/asystentnajmu-dane/drive-wyciagi.json \
         root_folder_id=<ID folderu Wyciagi>

   Sprawdzenie: `/workspace/bin/rclone lsf wyciagi:`.

Po tym przycisk zmienia nazwę na „Sprawdź przelewy (poczta i Drive)”.
Klucza nie wysyłaj e-mailem ani nie wklejaj do czatu; nie trafia do kopii zapasowej ani do repozytorium.
