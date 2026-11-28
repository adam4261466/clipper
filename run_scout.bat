@echo off
cd /d "%~dp0"
py -3.13 clipper.py scout
py -3.13 clipper.py run
