@echo off
title Monitor Local LLM — NVIDIA CMP 40HX (CUDA12, :1234)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_llm_cmp40hx.ps1" %*
pause
