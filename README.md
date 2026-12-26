# Koba-OS Backend API

The backend API service for **Koba-OS**, designed to run decoupled from the React frontend and serve requests for [vicoba.co.tz](https://vicoba.co.tz).

## Overview

This repository houses the REST API, database models, authentication, and business logic for Koba-OS. It is structured to deploy into its own isolated directory on NIDC shared cPanel hosting without conflicting with the frontend SPA.

## Deployment Architecture (cPanel)

```text
/home/vicobaco/public_html/
├── .htaccess          # Routes vicoba.co.tz traffic -> /frontend/
├── frontend/          # Koba-OS-frontend (React SPA)
└── backend/           # Koba-OS-backend (API service)
