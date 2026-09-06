#!/bin/bash

# Generate timestamp for backup filename
TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
BACKUP_FILE="/app/backups/vaultweb_backup_${TIMESTAMP}.json"

# Run Django dumpdata command directly
echo "Creating backup: $BACKUP_FILE"
docker compose exec -T backend python manage.py dumpdata \
    --exclude contenttypes \
    --exclude auth.permission \
    --exclude sessions \
    --indent 2 \
    --output "$BACKUP_FILE"

# Check if backup was successful
if [ $? -eq 0 ]; then
    # Compress the backup
    docker compose exec -T backend gzip "$BACKUP_FILE"
    echo "Backup created successfully: ${BACKUP_FILE}.gz"
    
    # List all backups
    echo "Available backups:"
    ls -lh /home/webapp/vault-web/vault-web-core/backups/*.gz 2>/dev/null | awk '{print "  - " $9 " (" $5 ")"}'
else
    echo "Backup failed!"
    exit 1
fi