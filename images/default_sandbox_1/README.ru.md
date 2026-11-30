# SSH-ключи и общий каталог

## Граница доверия

Пути в документе считаются относительно корня sndbx. Доступный для записи
каталог `/root/shared` не является источником SSH-доступа: конфигурация хоста
— единственный встроенный источник ключей.

## Управление ключами

При старте и перезапуске `on_system_start` получает доверенный
`ssh_keys` через `SNDBX_CONTEXT_JSON`. Если задано
`ssh_keys_managed: true`, hook полностью заменяет
`/root/.ssh/authorized_keys`; пустой список отзывает все ключи. Каталог имеет
режим `0700`, файл — `0600`, владелец — `root:root`.

Каждая песочница получает отдельный `/root/.ssh` внутри своей guest root
filesystem. Каталог `.ssh` с хоста туда не монтируется. При обновлении старого
образа hook отключает и удаляет legacy `sndbx-ssh-sync.timer`, service и
скрипты чтения JSON из общего каталога.

Изменение `ssh_keys` применяется после следующего restart/recreate. JSON-файлы
в `/root/shared` не имеют специального значения для SSH.

## Общий каталог

- На хосте: `./shared/default_sandbox_1/shared/`.
- В VM: `/root/shared/`.
- Режим в shipped overlay: `0750`.

Пример:

```bash
echo '{"job":"demo"}' > ./shared/default_sandbox_1/shared/job.json
cat /root/shared/job.json
echo '{"status":"done"}' > /root/shared/result.json
```

## Проверка

В VM проверьте `ls -la /root/.ssh`, `cat /root/.ssh/authorized_keys` и
отсутствие устаревшего timer. На хосте проверьте права:

```bash
stat ./shared/default_sandbox_1/shared/
```
