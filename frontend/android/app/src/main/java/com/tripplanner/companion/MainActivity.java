package com.tripplanner.companion;

import android.os.Bundle;

import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        registerPlugin(TripBackupFilesPlugin.class);
        super.onCreate(savedInstanceState);
    }
}
