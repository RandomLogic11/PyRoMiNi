#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
echo "Pulling latest PyRo updates from GitHub..."
git pull origin main
pip install -r requirements.txt --quiet
echo "Update complete! Start PyRo with: python main.py"
