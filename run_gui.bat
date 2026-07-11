@echo off
rem Launches the Earthwall GUI using the project's virtual environment.
rem Usage: run_gui.bat
cd /d "%~dp0"
call venv\Scripts\activate.bat
pythonw -m earthwall.gui
