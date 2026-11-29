@echo off
rem Runs the MoneyMakingMachine CLI through Python, avoiding the unsigned mmm.exe launcher that Windows App Control can block.
"%~dp0.venv\Scripts\python.exe" -m mmm.cli %*
